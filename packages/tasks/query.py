"""A paged snapshot. Only the selected page needs task definitions and grant checks."""

from collections import defaultdict
from contextlib import closing
import json

from packages.core import agent_store, goal_events, goal_store, patrol_schedule, task_inventory
from packages.core.agent_schedule import describe_time
from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import private_scope
from packages.core.profile_memory import ProfileError
from . import downloads

CATEGORIES = {
    "research": ("research", "read", "workflow"),
    "monitor": ("watch", "github", "schedule"),
    "patrol": ("patrol",),
    "goal": ("goal",),
    "ddl": ("ddl",),
    "download": downloads.PROVIDERS,
}
CATEGORY = {k: cat for cat, kinds in CATEGORIES.items() for k in kinds}
PAGE = 20
STAGES = {
    "active": ("queued", "running", "downloading", "ready", "pending", "sending", "active"),
    "awaiting": ("awaiting", "uncertain"),
    "paused": ("paused",),
    "failed": ("failed",),
    "ended": ("completed", "done", "sent", "expired", "cancelled"),
}
HISTORY = {"待继续", "部分失败", "读取失败", "已生成", "已建档", "无相关变化"}


def _index(c, s, group, available, category, stage, offset, now):
    parts, args = [], []
    scope = (s.bot_qq, s.owner_qq)
    if not group:
        if "agent_jobs" in available and category in ("", "research", "monitor", "patrol"):
            project = "j.project_id=0"
            if "private_projects" in available:
                project += """ OR EXISTS (SELECT 1 FROM private_projects p
                           WHERE p.scope=? AND p.id=j.project_id AND p.status='active')"""
            parts.append(f"""SELECT j.id AS id,j.kind AS kind,j.state AS state,j.updated AS sort_time
                         FROM agent_jobs j WHERE bot=? AND owner=? AND kind IN (SELECT value FROM json_each(?)) AND ({project})""")
            args.extend((*scope, json.dumps((*CATEGORIES["research"], *CATEGORIES["monitor"], "patrol"))))
            if "private_projects" in available:
                args.append(private_scope(s))
        if "agent_goals" in available and category in ("", "goal"):
            parts.append("""SELECT id AS id,'goal' AS kind,
                        CASE WHEN ends<=? AND state NOT IN ('done','cancelled') THEN 'expired' ELSE state END AS state,
                        updated AS sort_time FROM agent_goals WHERE bot=? AND owner=?""")
            args.extend((now, *scope))
        if "ddl_reminders" in available and category in ("", "ddl"):
            parts.append("""SELECT id AS id,'ddl' AS kind,status AS state,updated_at AS sort_time
                         FROM ddl_reminders WHERE owner_id=? AND status!='deleted'""")
            args.append(s.owner_qq)
    if category in ("", "download"):
        for sql, params in downloads.sources(s, group, available, index_only=True):
            parts.append(sql)
            args.extend(params)
    if not parts:
        return []
    kinds = CATEGORIES[category] if category else tuple(CATEGORY)
    args.append(json.dumps(kinds))
    where = " WHERE kind IN (SELECT value FROM json_each(?))"
    if stage:
        where += " AND state IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(STAGES[stage]))
    sql = (
        "SELECT * FROM ("
        + " UNION ALL ".join(parts)
        + ")"
        + where
        + " ORDER BY sort_time DESC,kind DESC,id DESC LIMIT ? OFFSET ?"
    )
    return c.execute(sql, (*args, PAGE + 1, offset)).fetchall()


def _actions(kind, status, valid, once=False, unknown=False):
    if status not in ("awaiting", "queued", "running", "paused", "failed"):
        return []
    actions = []
    if status in ("queued", "running"):
        if (
            valid
            and not unknown
            and status == "queued"
            and (kind == "goal" or (kind == "patrol" and not once))
        ):
            actions.append("check")
        actions.append("pause")
    elif valid:
        actions.append({"awaiting": "approve", "paused": "resume", "failed": "retry"}[status])
    if kind != "workflow" and not unknown:
        actions.append("edit")
    if kind == "goal" and status != "awaiting":
        actions.append("complete")
    actions.append("cancel")
    return actions


def _summary(s, row, *, title, frequency, next_at=0, result="", reason="", todo="", actions=(), ends=0):
    kind = row["kind"]
    # Match QQ's credential, mail, link and contact redaction. Do not expose
    # definitions, prompts, source details, delivery errors or report text.
    fallback = {"ddl": "私人提醒", "bili": "B站下载", "pixiv": "Pixiv 下载"}
    clean = task_inventory._title(title, s, kind if kind not in fallback else "research")
    if kind in fallback and clean == task_inventory._KINDS["research"]:
        clean = fallback[kind]
    return dict(
        id=str(row["id"]),
        kind=kind,
        category=CATEGORY[kind],
        title=clean,
        state=row["state"],
        label=agent_store.LABELS.get(row["state"], "已到期"),
        updated=row["updated"],
        frequency=frequency,
        next_at=next_at or 0,
        ends=ends,
        result=result,
        reason=reason,
        todo=todo,
        actions=list(actions),
    )


def _download(s, r):
    from packages.core import bilibili, pixiv

    d = downloads.public(r)
    status = d["state"]
    reason = ""
    if status == "failed" or d["error"]:
        errors = bilibili.ERRORS if r["kind"] == "bili" else pixiv.ERRORS
        reason = errors.get(d["error"], "发送失败" if r["original"] == "ready" else "下载失败")
    todo = "请先在 QQ 核对是否收到" if status == "uncertain" else "检查下载或投递情况" if reason else ""
    actions = (["cancel"] if d["can_cancel"] else []) + (["resend", "resend_file"] if d["can_resend"] else [])
    label = d["label"] if status in downloads.LABELS else "待核对"
    item = _summary(
        s,
        r,
        title=d["title"],
        frequency="单次",
        actions=actions,
        next_at=r["next_at"] if status in ("queued", "pending") else 0,
        result=label if status not in ("queued", "downloading") else "",
        reason=reason,
        todo=todo,
    )
    item["label"] = label
    return item


def _merged_receipts(c, s, rows):
    """A grouped reminder is in the brief, independent of any subsequent detail delivery."""
    missing = [r["job"] for r in rows if r["job"] and not r["receipt"]]
    if not missing:
        return {}
    return dict(
        c.execute(
            """SELECT j.id, CASE WHEN ack.token IS NOT NULL THEN 'sent' ELSE o.status END
           FROM personal_packages p
           JOIN json_each(CASE WHEN p.kind IN ('ddl','briefing') AND json_valid(p.source)
                          THEN p.source ELSE '{}' END,'$.jobs') ref
           JOIN ddl_jobs j ON j.id=json_extract(ref.value,'$[0]') AND j.revision=json_extract(ref.value,'$[1]')
           LEFT JOIN personal_receipts ack ON ack.token=p.token AND ack.part='brief'
           LEFT JOIN outbox o ON o.dedupe_key='personal:'||p.token||':brief'
                 AND o.target_kind='private' AND o.target_id=p.owner AND o.body=p.token
           WHERE p.bot=? AND p.owner=? AND p.kind IN ('ddl','briefing')
             AND j.id IN (SELECT value FROM json_each(?)) ORDER BY p.created""",
            (s.bot_qq, s.owner_qq, json.dumps(missing)),
        )
    )


def _reminders(c, s, ids, now):
    enabled = state(c, "features", "ddl", s.ddl_enabled)
    rows = c.execute(
        """SELECT r.id,'ddl' AS kind,r.status AS state,r.updated_at AS updated,
            r.title,r.remind_minutes,r.due_at,j.id AS job,o.status AS receipt,
            (SELECT min(scheduled_at) FROM ddl_jobs WHERE reminder_id=r.id
               AND revision=r.revision AND queued_at IS NULL) AS next_at
            FROM ddl_reminders r LEFT JOIN ddl_jobs j ON j.id=(
               SELECT id FROM ddl_jobs WHERE reminder_id=r.id AND revision=r.revision AND queued_at IS NOT NULL
               ORDER BY scheduled_at DESC,id DESC LIMIT 1)
            LEFT JOIN outbox o ON o.dedupe_key='ddl:'||r.id||':'||r.revision||':'||j.id
               AND o.target_kind='private' AND o.target_id=r.owner_id
            WHERE r.owner_id=? AND r.id IN (SELECT value FROM json_each(?))""",
        (s.owner_qq, json.dumps(ids)),
    ).fetchall()
    merged = _merged_receipts(c, s, rows)
    for r in rows:
        active = r["state"] == "active"
        receipt = r["receipt"] or merged.get(r["job"])
        if r["job"] and not receipt:
            receipt = "uncertain"
        todo = "已逾期，请核对进度" if now > r["due_at"] else "待完成"
        if receipt == "uncertain":
            todo = "请先核对 QQ 回执"
        offsets = ["到期时" if not n else f"提前 {n} 分钟" for n in json.loads(r["remind_minutes"])]
        item = _summary(
            s,
            r,
            title=r["title"],
            frequency="、".join(offsets) or "不提醒",
            ends=r["due_at"],
            result=("已发送提醒" if receipt == "sent" else downloads.LABELS.get(receipt, ""))
            if active
            else "已完成",
            reason="提醒投递失败" if receipt == "failed" else "提醒已关闭" if active and not enabled else "",
            next_at=r["next_at"] if active and enabled else 0,
            todo=todo if active else "",
            actions=["edit", "complete", "delete"] if active else [],
        )
        item["label"] = "待完成" if active else "已完成"
        yield item


class TaskQuery:
    """Uses the existing job store's bot/owner binding and clock. Never installs tables."""

    def __init__(self, settings, db, store):
        self.settings, self.db, self.store = settings, db, store

    def page(self, *, group=0, category="", stage="", offset=0):
        if category not in ("", *CATEGORIES) or stage not in ("", *STAGES) or not 0 <= offset <= 100000:
            raise ProfileError("任务筛选条件无效。", 422)
        s = self.settings
        with closing(self.db.connect()) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            if self.store.scope != (s.bot_qq, s.owner_qq) or not route(c, s):
                raise ProfileError("私人助手尚未启动或主人账号已变更。", 403)
            gid = downloads.group_scope(c, s, group)
            available = downloads.tables(c)
            now = self.store.clock()
            rows = _index(c, s, gid, available, category, stage, offset, now)
            ids = defaultdict(list)
            for row in rows[:PAGE]:
                key = row["kind"]
                ids[key if key in ("goal", "ddl", *downloads.PROVIDERS) else "job"].append(row["id"])
            items = {}
            for item in self._details(c, gid, available, ids, now):
                items[item["kind"], item["id"]] = item
            return dict(
                group=str(gid),
                offset=offset,
                more=len(rows) > PAGE,
                items=[items[r["kind"], str(r["id"])] for r in rows[:PAGE]],
            )

    def _details(self, c, gid, available, ids, now):
        s = self.settings
        for row in downloads.details(c, s, gid, available, ids):
            yield _download(s, row)
        if ids["ddl"]:
            yield from _reminders(c, s, ids["ddl"], now)
        history = (
            """(SELECT status FROM patrol_history h WHERE h.job=j.id AND h.version=j.version
                        ORDER BY run DESC LIMIT 1)"""
            if "patrol_history" in available
            else "NULL"
        )
        if ids["goal"]:
            for row in c.execute(
                f"""SELECT j.id,j.bot,j.owner,j.version,j.state,j.spec,j.starts,j.ends,j.next_at,j.interval,
                        j.runs,j.changes,j.unknown,j.updated,'goal' AS kind,{history} AS history,
                        EXISTS(SELECT 1 FROM agent_goal_sources a WHERE a.goal=j.id AND a.failures>0) AS failures
                        FROM agent_goals j WHERE bot=? AND owner=?
                     AND id IN (SELECT value FROM json_each(?))""",
                (*self.store.scope, json.dumps(ids["goal"])),
            ):
                yield self._goal(c, goal_store.decode(row), now)
        if ids["job"]:
            enabled = state(c, "features", "personal_agent", True)
            for row in c.execute(
                f"""SELECT j.id,j.kind,j.state,j.version,j.title,j.spec,j.updated,
                    j.next_at,j.reason,j.project_id,j.run,{history} AS history,
                    EXISTS (SELECT 1 FROM agent_reports a WHERE a.job=j.id AND a.version=j.version
                    AND a.run=j.run-1 AND a.bot=j.bot AND a.owner=j.owner) AS reported
                    FROM agent_jobs j WHERE j.bot=? AND j.owner=? AND j.kind!='goal'
                    AND j.id IN (SELECT value FROM json_each(?))""",
                (*self.store.scope, json.dumps(ids["job"])),
            ):
                yield self._job(c, row, now, enabled)

    def _job(self, c, row, now, enabled):
        s, kind, status = self.settings, row["kind"], row["state"]
        spec = json.loads(row["spec"])
        rule = spec.get("schedule", {}) if kind == "patrol" else {}
        frequency = (
            patrol_schedule.describe(rule)
            if rule
            else describe_time(spec)
            if kind in CATEGORIES["monitor"]
            else "单次"
        )
        ends = rule.get("until", 0)
        reason = agent_store.reason_text(row["reason"]) if row["reason"] else ""
        todo = ""
        valid = status not in ("done", "cancelled")
        if valid and status in ("awaiting", "paused") and rule.get("once") and rule["once"] <= now:
            valid, todo = False, "执行时间已过，请重新设置"
        elif valid and status == "awaiting" and now - row["updated"] > 86400:
            valid, todo = False, "审批已过期，请重新核对规则"
        elif valid and ends and now >= ends:
            valid, todo = False, "规则已到期，请重新设置"
        elif valid and not enabled:
            valid, todo = False, "后台任务已暂停"
        elif valid and not task_inventory._job_authorized(c, self, row, spec):
            valid, todo = False, "来源或授权已失效，请核对"
        elif (
            valid
            and kind == "workflow"
            and status in ("paused", "failed")
            and c.execute(
                """SELECT 1 FROM personal_packages p JOIN outbox o ON o.body=p.token WHERE p.bot=? AND p.owner=?
            AND p.source=? AND p.kind='workflow' AND o.status IN ('sending','uncertain','sent','pending') LIMIT 1""",
                (*self.store.scope, row["id"]),
            ).fetchone()
        ):
            valid, todo = False, "已有投递记录，请在 QQ 核对"
        unknown = kind == "workflow" and row["reason"] in ("uncertain", "interrupted")
        todo = todo or (
            "先核对上次执行结果"
            if unknown
            else {
                "awaiting": "核对规则并确认启动",
                "failed": "检查失败原因",
                "paused": "核对后恢复或取消",
            }.get(status, "")
        )
        result = row["history"] if row["history"] in HISTORY else ""
        if not result:
            result = (
                "执行未完成"
                if reason
                else "已生成报告"
                if row["reported"]
                else "已完成"
                if status == "done"
                else ""
            )
            if not result and row["run"] > 1 and kind in ("watch", "github"):
                result = "本轮未生成报告"
        item = _summary(
            s,
            row,
            title=row["title"],
            frequency=frequency,
            ends=ends,
            next_at=row["next_at"] if valid and status == "queued" else 0,
            result=result,
            reason=reason,
            todo=todo,
            actions=_actions(kind, status, valid, rule.get("once"), unknown),
        )
        return dict(item, version=row["version"])

    def _goal(self, c, g, now):
        s, spec, status = self.settings, g["spec"], g["state"]
        if now >= g["ends"] and status not in goal_store.TERMINAL:
            g["state"] = status = "expired"
        valid = status not in goal_store.TERMINAL and goal_store.authorized(c, s, g)
        todo, reason, result = "", "", ""
        if valid and status == "awaiting" and now - g["updated"] > 86400:
            valid, todo = False, "审批已过期，请重新核对规则"
        elif not valid and status not in goal_store.TERMINAL:
            todo = "来源或授权已失效，请核对"
        elif g["unknown"]:
            todo = "请先核对上次执行结果"
        elif status == "awaiting":
            todo = "核对范围和期限并确认启动"
        elif valid and status in goal_store.ACTIVE and now >= g["starts"]:
            counts = goal_events.counts(c, g, now, set())
            if n := counts["conflicts"] + counts["pending"]:
                todo = f"待核对事件或草稿 {n} 项"
        if status == "paused" and not todo:
            todo = "核对后恢复或结束"
        if valid and g["runs"]:
            status_text = {"ok": "本轮检查完成", "partial": "本轮部分完成"}.get(g["history"], "已检查")
            result = f"{status_text}，累计 {g['runs']} 轮、{g['changes']} 次变化"
            if g["failures"]:
                reason = "部分来源读取失败，请核对授权和执行记录"
        frequency = f"每 {spec['normal_minutes']} 分钟"
        if spec["fast_minutes"] != spec["normal_minutes"]:
            frequency += f"，临近截止每 {spec['fast_minutes']} 分钟"
        if (
            valid
            and status in goal_store.ACTIVE
            and g["interval"]
            and g["interval"] != spec["normal_minutes"]
        ):
            frequency += f"（当前约 {g['interval']:.0f} 分钟）"
        scheduled = valid and status == "queued" and not g["unknown"] and g["next_at"] < g["ends"]
        return _summary(
            s,
            g,
            title=spec["objective"],
            frequency=frequency,
            ends=g["ends"],
            next_at=g["next_at"] if scheduled else 0,
            result=result,
            reason=reason,
            todo=todo,
            actions=_actions(
                "goal", status, valid and (not g["unknown"] or status == "paused"), unknown=g["unknown"]
            ),
        )
