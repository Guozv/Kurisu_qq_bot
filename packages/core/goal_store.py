"""Owner goals are distinct from fixed patrols. Only explicit approvals activate them."""

from __future__ import annotations

from contextlib import closing
import json
import math
import secrets

from packages.core.model_center import pins
from . import agent_mode, goal_events, goal_followups, goal_graph, goal_tools, patrol, site_reader
from .agent_metrics import SQL as METRICS, run_limit
from .agent_store import packed
from .goal_schedule import schedule, morning
from .personal_delivery import put, state
from .private_hybrid import clean, private_scope

KINDS = ["ddl", "health", "site", "gmail", "web", "search", "github", "papers", "project"]
TERMINAL = {"done", "expired", "cancelled"}
ACTIVE = {"queued", "running"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_goals(
 id TEXT PRIMARY KEY REFERENCES agent_jobs(id) ON DELETE CASCADE, bot INTEGER NOT NULL, owner INTEGER NOT NULL,
 version INTEGER DEFAULT 1, epoch INTEGER DEFAULT 1, state TEXT NOT NULL, spec TEXT NOT NULL,
 created REAL, starts REAL, ends REAL, next_at REAL, review_at REAL, reason TEXT, interval REAL,
 run INTEGER DEFAULT 1, runs INTEGER DEFAULT 0, changes INTEGER DEFAULT 0, progress TEXT DEFAULT '',
 lease TEXT DEFAULT '', until_at REAL DEFAULT 0, unknown INTEGER DEFAULT 0, dirty INTEGER DEFAULT 0,
 updated REAL, next_plan TEXT DEFAULT '', last_check REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS goal_due ON agent_goals(bot,owner,state,next_at);
CREATE TABLE IF NOT EXISTS agent_goal_runs(
 goal TEXT REFERENCES agent_goals(id) ON DELETE CASCADE,version INTEGER,run INTEGER,started REAL,
 tools INTEGER DEFAULT 0,replans INTEGER DEFAULT 0,elapsed REAL DEFAULT 0,charged_at REAL DEFAULT 0,
 inflight INTEGER DEFAULT 0,finished REAL DEFAULT 0,reason TEXT DEFAULT '', plan TEXT DEFAULT '',
 PRIMARY KEY(goal,run));
CREATE TABLE IF NOT EXISTS agent_goal_sources(
 goal TEXT REFERENCES agent_goals(id) ON DELETE CASCADE,idx INTEGER,checkpoint TEXT DEFAULT '{}',
 deadline REAL DEFAULT 0,failures INTEGER DEFAULT 0,reason TEXT DEFAULT '',checked REAL DEFAULT 0,
 PRIMARY KEY(goal,idx));
CREATE TABLE IF NOT EXISTS agent_goal_commands(bot INTEGER,owner INTEGER,mid TEXT,goal TEXT,version INTEGER,
 created REAL,PRIMARY KEY(bot,owner,mid));
CREATE TRIGGER IF NOT EXISTS goal_job_sync AFTER UPDATE ON agent_goals BEGIN
 UPDATE agent_jobs SET updated=NEW.updated,version=NEW.version,run=NEW.run,lease=NEW.lease,
 until_at=NEW.until_at,next_at=NEW.next_at WHERE id=NEW.id AND kind='goal';
END;
"""


# A later return to an earlier owner or a revoked site grant must not
# revive the previous plan. Renewing an expired login preserves the grant.
_GRANTS = """
CREATE TRIGGER IF NOT EXISTS goal_personal_disabled BEFORE INSERT ON state
WHEN NEW.namespace='features' AND NEW.key='personal_agent' AND json_extract(NEW.value,'$')=0
BEGIN
 INSERT INTO agent_goal_grants VALUES(NEW.namespace,NEW.key,1)
 ON CONFLICT(namespace,key) DO UPDATE SET generation=generation+1;
END;
CREATE TRIGGER IF NOT EXISTS goal_owner_switch BEFORE INSERT ON state
WHEN NEW.namespace='personal_delivery' AND NEW.key='active' AND EXISTS (
 SELECT 1 FROM state WHERE namespace=NEW.namespace AND key=NEW.key AND
 (json_extract(value,'$.owner') IS NOT json_extract(NEW.value,'$.owner')
  OR json_extract(value,'$.bot') IS NOT json_extract(NEW.value,'$.bot')))
BEGIN
 INSERT INTO agent_goal_grants VALUES(NEW.namespace,NEW.key,1)
 ON CONFLICT(namespace,key) DO UPDATE SET generation=generation+1;
END;
CREATE TRIGGER IF NOT EXISTS goal_site_revoke BEFORE INSERT ON state
WHEN NEW.namespace='site_reader_accounts'
BEGIN
 INSERT INTO agent_goal_grants
 SELECT NEW.namespace,NEW.key||':'||old_grant.key,1
 FROM state a,json_each(a.value) old_grant
 LEFT JOIN json_each(NEW.value) replacement ON old_grant.key=replacement.key
 WHERE a.namespace=NEW.namespace AND a.key=NEW.key
 AND json_extract(old_grant.value,'$.status') IN ('active','expired')
 AND (coalesce(json_extract(replacement.value,'$.status'),'') NOT IN ('active','expired')
   OR json_extract(old_grant.value,'$.targets') IS NOT json_extract(replacement.value,'$.targets'))
 ON CONFLICT(namespace,key) DO UPDATE SET generation=generation+1;
END;
"""


def _grants(c, s, sources, links):
    keys = {("personal_delivery", "active"), ("features", "personal_agent")}
    for item in sources:
        if item["kind"] == "site":
            keys.add((site_reader.NS, private_scope(s) + ":" + item["account"]))
    for link in links:
        job = c.execute(
            "SELECT kind,spec FROM agent_jobs WHERE id=? AND version=? AND bot=? AND owner=?",
            (link["id"], link["version"], s.bot_qq, s.owner_qq),
        ).fetchone()
        if not job:
            raise ValueError("关联任务已失效。")
        if job["kind"] == "patrol":
            kinds = {src["kind"] for src in json.loads(job["spec"])["sources"]}
            if "ddl" in kinds:
                keys.add(("features", "ddl"))
        else:
            kinds = {job["kind"]}
        if kinds & {"web", "search", "research", "github", "papers", "read", "watch", "schedule"}:
            keys.add(("features", "linkreader"))
        if kinds & {"search", "research", "github", "papers"}:
            keys.add(("features", "websearch"))
    return {ns + ":" + k: n for ns, k in keys if (n := goal_tools._generation(c, ns, k))}


def settings(c, s):
    return {"enabled": True, "revision": 0, **state(c, "goal_mode", private_scope(s), {})}


def decode(r):
    return dict(r, spec=json.loads(r["spec"]))


def authorized(c, s, g, *, allow_expired=False):
    try:
        patrol.require(c, s)
        spec = g["spec"]
        if not settings(c, s)["enabled"] or (g["bot"], g["owner"]) != (s.bot_qq, s.owner_qq):
            return False
        links = goal_graph.links(c, s, spec.get("links", []))
        if spec.get("_grants", {}) != _grants(c, s, spec["sources"], links):
            return False
        for src in spec["sources"]:
            if goal_tools.allowed(c, s, src):
                continue
            # An expired login can still cause a fault notice. It never grants a read.
            if not allow_expired or src["kind"] != "site":
                return False
            grant = state(c, site_reader.NS, private_scope(s), {}).get(src["account"], {})
            if (
                grant.get("status") != "expired"
                or src["target"] not in grant.get("targets", [])
                or src["generation"] != agent_mode.current(c, s)["revision"]
            ):
                return False
        return True
    except (KeyError, ValueError, TypeError):
        return False


def blocked_events(c, s, goal):
    """Call after the goal-wide grant check. Login expiry only affects its own evidence."""
    expired = [
        idx
        for idx, src in enumerate(goal["spec"]["sources"])
        if src["kind"] == "site" and not goal_tools.allowed(c, s, src)
    ]
    if not expired:
        return set()
    # An event can include multiple sources, including prior values in a change
    # notice or conflict. Keep the entire record private until all are usable.
    return {
        row[0]
        for row in c.execute(
            """SELECT DISTINCT e.id FROM agent_events e JOIN agent_event_evidence p ON p.event=e.id
            WHERE e.goal=? AND e.goal_version=? AND p.source IN (SELECT value FROM json_each(?))""",
            (goal["id"], goal["version"], packed(expired)),
        )
    }


def current(c, s, goal, now, preview=False):
    r = c.execute(
        "SELECT * FROM agent_goals WHERE id=? AND version=? AND epoch=?",
        (goal["id"], goal["version"], goal["epoch"]),
    ).fetchone()
    if not r or r["state"] not in ACTIVE or not r["starts"] <= now < r["ends"]:
        return False
    if goal.get("lease") and not (
        r["lease"] == goal["lease"] and r["run"] == goal["run"] and r["until_at"] > now
    ):
        return False
    stored = decode(r)
    if "spec" in goal and goal["spec"] != stored["spec"]:
        return False
    return authorized(c, s, stored, allow_expired=True)


def stop(c, g, dest, reason, now):
    goal_followups.stop(c, g, dest, now)
    if dest in TERMINAL:
        pins.forget(c, g["bot"], "goal", g["id"])
    # Charge work up to the last heartbeat even if the lease supplied by the
    # worker predates it. Time spent paused does not consume the round budget.
    c.execute(
        """UPDATE agent_goal_runs SET elapsed=elapsed+max(0,min(?,(
        SELECT until_at FROM agent_goals WHERE id=?))-charged_at),charged_at=0
        WHERE goal=? AND run=? AND charged_at>0""",
        (now, g["id"], g["id"], g["run"]),
    )
    c.execute(
        """UPDATE agent_goals SET state=?,epoch=epoch+1,lease='',until_at=0,next_at=0,reason=?,updated=?,
        unknown=max(unknown,EXISTS(SELECT 1 FROM agent_goal_runs WHERE goal=? AND run=? AND inflight))
        WHERE id=?""",
        (dest, reason, now, g["id"], g["run"], g["id"]),
    )


def ddl_deadlines(c, g, now):
    if not any(src["kind"] == "ddl" for src in g["spec"]["sources"]):
        return []
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='ddl_reminders'").fetchone():
        return []
    return [
        r[0]
        for r in c.execute(
            """SELECT due_at FROM ddl_reminders WHERE owner_id=? AND
     status='active' AND due_at>? ORDER BY due_at LIMIT 1""",
            (g["owner"], now),
        )
    ]


def public_spec(spec):
    public = dict(spec, sources=goal_tools.inputs(spec["sources"]))
    public.pop("_grants", None)
    return public


def _history(c, g, *, restricted):
    """Keep the timeline local. Only the known status text is safe to display."""
    runs = [
        dict(r, steps=[])
        for r in c.execute(
            """SELECT r.run,r.finished AS at,coalesce(h.status,'review') AS status,
            coalesce(h.detail,r.reason) AS detail,r.tools,r.replans,r.elapsed,
            coalesce(cast(u.result AS INTEGER),current_use.requests,0) AS gpt,
            (u.result IS NOT NULL OR current_use.requests IS NOT NULL) AS usage_recorded
            FROM agent_goal_runs r LEFT JOIN patrol_history h ON h.job=r.goal
            AND h.run=r.run AND h.version=r.version
            LEFT JOIN agent_steps u ON u.job=r.goal AND u.version=r.version AND u.run=r.run AND u.step='usage'
            LEFT JOIN agent_run_usage current_use ON current_use.job=r.goal AND current_use.run=r.run
            AND current_use.bot=? AND current_use.owner=?
            WHERE r.goal=? AND r.version=? AND r.finished>0 ORDER BY r.run DESC LIMIT 60""",
            (g["bot"], g["owner"], g["id"], g["version"]),
        )
    ]
    if not runs:
        return runs
    by_run = {r["run"]: r for r in runs}
    if restricted:
        for r in runs:
            r["detail"] = "部分来源不可用，已隐藏相关记录"
        return runs
    sources = [patrol.NAMES.get(s["kind"], "项目资料") for s in g["spec"]["sources"]]
    sources.extend("关联任务" for _ in g["spec"]["links"])
    for run, step, value in c.execute(
        """SELECT run,step,result FROM agent_steps WHERE job=? AND version=? AND run BETWEEN ? AND ?
        AND step!='usage' ORDER BY run,rowid""",
        (g["id"], g["version"], runs[-1]["run"], runs[0]["run"]),
    ):
        if run not in by_run:
            continue
        steps = by_run[run]["steps"]
        if step == "review":
            steps.append("早间进度核对 · " + json.loads(value))
        elif step == "order":
            steps.append("按授权范围调整来源顺序")
        elif step == "adjust":
            steps.append("根据本轮结果复核后续来源顺序")
        elif step.startswith("source:"):
            idx = int(step.split(":")[1])
            # Initial 4.9.1 records used plain local status text.
            try:
                status = json.loads(value)
            except json.JSONDecodeError:
                status = value
            steps.append(f"{sources[idx]} · {status}")
    return runs


class Goals:
    def __init__(self, s, db, store):
        self.s, self.db, self.store = s, db, store
        self.scope = store.scope
        self.clock = store.clock
        from . import goal_delivery, goal_dialogue
        from services.ddl_reminder import ReminderService

        db.execute_script(
            METRICS
            + SCHEMA
            + goal_tools.SCHEMA
            + _GRANTS
            + goal_graph.SCHEMA
            + goal_events.SCHEMA
            + goal_followups.SCHEMA
            + goal_delivery.SCHEMA
            + goal_dialogue.SCHEMA
        )
        with closing(db.connect()) as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name='ddl_reminders'").fetchone():
                ReminderService(s, db)

    def toggle(self, value, revision):
        with self.db.transaction() as c:
            cfg = settings(c, self.s)
            if type(value) is not bool or type(revision) is not int or revision != cfg["revision"]:
                raise ValueError("设置已更新，请刷新。")
            put(c, "goal_mode", private_scope(self.s), dict(enabled=value, revision=revision + 1))
            if not value:
                for r in c.execute(
                    "SELECT * FROM agent_goals WHERE bot=? AND owner=? AND state IN ('queued','running')",
                    self.scope,
                ).fetchall():
                    stop(c, r, "paused", "长期目标已关闭，重新开启后需手动恢复", self.clock())

    def get(self, c, gid, version=None):
        row = c.execute(
            "SELECT * FROM agent_goals WHERE id=? AND bot=? AND owner=?", (gid, *self.scope)
        ).fetchone()
        if not row or (version is not None and (type(version) is not int or version != row["version"])):
            raise ValueError("目标不存在或已更新，请刷新后核对。")
        return decode(row)

    def _spec(self, params):
        now = self.clock()
        if not isinstance(params, dict) or set(params) - {
            "objective",
            "screening",
            "condition",
            "starts",
            "ends",
            "normal_minutes",
            "fast_minutes",
            "sources",
            "links",
        }:
            raise ValueError("请检查目标字段。")

        def field(key, default=""):
            value = params.get(key, default)
            if not clean(value, self.s, limit=1000) or len(value) > 1000:
                raise ValueError("请填写有效的目标和完成条件，不要包含凭据。")
            return value.strip()

        from packages.agent.goal_screen import LABELS

        if "screening" in params and (not isinstance(params["screening"], str) or params["screening"] not in LABELS):
            raise ValueError("请核对目标的资料筛选方式。")
        start = params.get("starts", now)
        end = params.get("ends", now + 30 * 86400)
        fast = params.get("fast_minutes", 60)
        normal = params.get("normal_minutes", 360)
        if (
            not all(type(t) in (int, float) and abs(t) < 1e12 and math.isfinite(t) for t in (start, end))
            or not now - 86400 <= start < end <= now + 366 * 86400
            or end <= now
        ):
            raise ValueError("请核对有效期，结束时间须在未来 366 天内。")
        if type(fast) is not int or type(normal) is not int or not 15 <= fast <= normal <= 1440:
            raise ValueError("间隔须为 15 至 1440 分钟，临近截止的间隔不能更长。")
        sources = goal_tools.validate(self.s, self.db, params.get("sources"), now)
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            patrol.require(c, self.s)
            links = goal_graph.links(c, self.s, params.get("links", []))
            grants = _grants(c, self.s, sources, links)
        return dict(
            objective=field("objective"),
            **({"screening": params["screening"]} if "screening" in params else {}),
            condition=field("condition", "持续跟进至目标到期"),
            starts=start,
            ends=end,
            normal_minutes=normal,
            fast_minutes=fast,
            sources=sources,
            links=links,
            _grants=grants,
        )

    def preview(self, params):
        return public_spec(self._spec(params))

    def create(self, params, mid, *, goal_id=None, version=None):
        spec = self._spec(params)
        now = self.clock()
        with self.db.transaction() as c:
            old = c.execute(
                "SELECT goal FROM agent_goal_commands WHERE bot=? AND owner=? AND mid=?", (*self.scope, mid)
            ).fetchone()
            if old:
                return self.view(c, self.get(c, old[0]))
            if not authorized(c, self.s, dict(bot=self.scope[0], owner=self.scope[1], spec=spec)):
                raise ValueError("长期目标或来源未启用。")
            if goal_id:
                g = self.get(c, goal_id, version)
                if version is None or g["state"] in TERMINAL or g["unknown"]:
                    raise ValueError("无法修改此目标。")
                if c.execute(
                    "SELECT 1 FROM agent_goal_runs WHERE goal=? AND run=? AND inflight", (goal_id, g["run"])
                ).fetchone():
                    raise ValueError("模型请求处理中，请稍后再修改。")
                goal_followups.stop(c, g, "stale", now)
                pins.forget(c, g["bot"], "goal", goal_id)
                c.execute("DELETE FROM agent_goal_sources WHERE goal=?", (goal_id,))
                c.execute("DELETE FROM agent_goal_stage WHERE goal=?", (goal_id,))
                c.execute(
                    "UPDATE agent_goal_drafts SET status='stale',decided=? WHERE goal=? AND status='pending'",
                    (now, goal_id),
                )
                c.execute(
                    """UPDATE agent_goals SET version=version+1,epoch=epoch+1,run=run+1,changes=0,progress='',
                next_plan='',dirty=0,lease='',until_at=0,last_check=0 WHERE id=?""",
                    (goal_id,),
                )
            else:
                goal_id = "g" + secrets.token_hex(6)
                # An inert job ties steps, usage and history together. It is never
                # eligible for the legacy scheduler, even on binary rollback.
                c.execute(
                    """INSERT INTO agent_jobs(id,bot,owner,kind,title,spec,project_id,memory_epoch,state,created,updated,next_at)
                VALUES(?,?,?,'goal','长期目标','{"kind":"goal"}',0,0,'goal',?,?,0)""",
                    (goal_id, *self.scope, now, now),
                )
                c.execute(
                    "INSERT INTO agent_goals(id,bot,owner,state,spec,created) VALUES(?,?,?,'awaiting','{}',?)",
                    (goal_id, *self.scope, now),
                )
            c.execute(
                """UPDATE agent_goals SET state='awaiting',starts=?,ends=?,next_at=0,review_at=?,spec=?,updated=?,
            reason='等待主人确认授权范围和期限',interval=? WHERE id=?""",
                (
                    spec["starts"],
                    spec["ends"],
                    morning(max(spec["starts"], now)),
                    packed(spec),
                    now,
                    spec["normal_minutes"],
                    goal_id,
                ),
            )
            c.executemany(
                "INSERT INTO agent_goal_sources(goal,idx) VALUES(?,?)",
                [(goal_id, i) for i in range(len(spec["sources"]) + len(spec["links"]))],
            )
            g = self.get(c, goal_id)
            goal_graph.build(c, g)
            c.execute(
                "INSERT INTO agent_goal_commands VALUES(?,?,?,?,?,?)",
                (*self.scope, mid, goal_id, g["version"], now),
            )
            return self.view(c, g)

    def control(self, gid, version, action, *, confirmed_unknown=False):
        now = self.clock()
        with self.db.transaction() as c:
            g = self.get(c, gid, version)
            a = g["state"]
            if type(version) is not int or a in TERMINAL:
                raise ValueError("目标已结束或版本无效。")
            if now >= g["ends"]:
                stop(c, g, "expired", "已到期，不自动续期", now)
            elif action in ("cancel", "complete") or (action == "pause" and a in ACTIVE):
                dest, label = {
                    "cancel": ("cancelled", "主人已取消"),
                    "complete": ("done", "主人已结束"),
                    "pause": ("paused", "主人已暂停"),
                }[action]
                stop(c, g, dest, label, now)
            elif (action, a) in {("approve", "awaiting"), ("resume", "paused"), ("check", "queued")}:
                if not authorized(c, self.s, g):
                    raise ValueError("来源或授权已变更，请编辑并重新确认。")
                if g["unknown"] and confirmed_unknown is not True:
                    raise ValueError("上次模型请求状态不明，请核对后再恢复。")
                if action == "approve" and now - g["updated"] > 86400:
                    raise ValueError("审批已超过 24 小时，请编辑后重新确认。")
                if action == "approve":
                    pins.remember(c, g["bot"], "goal", gid)
                at = max(g["starts"], now)
                if action != "check" and g["last_check"]:
                    at = max(at, g["last_check"] + g["spec"]["fast_minutes"] * 60)
                if action == "check":
                    c.execute(
                        """UPDATE agent_goal_sources SET deadline=0,
                    reason=CASE WHEN reason LIKE '登录失效%' THEN '' ELSE reason END WHERE goal=?""",
                        (gid,),
                    )
                if g["unknown"]:
                    c.execute("UPDATE agent_goal_runs SET inflight=0 WHERE goal=? AND run=?", (gid, g["run"]))
                c.execute(
                    """UPDATE agent_goals SET state='queued',unknown=0,next_at=?,reason=?,updated=? WHERE id=?""",
                    (
                        at,
                        {
                            "approve": "按已确认的时间开始",
                            "resume": "已恢复原有计划",
                            "check": "主人要求立即检查",
                        }[action],
                        now,
                        gid,
                    ),
                )
            else:
                raise ValueError("目标状态已变化，请刷新后操作。")
            updated = self.get(c, gid)
            if action == "resume" and updated["state"] == "queued":
                goal_followups.sync(c, updated, now)
            return self.view(c, updated)

    def _review(self, gid, version, operation, *args):
        with self.db.transaction() as c:
            g = self.get(c, gid, version)
            now = self.clock()
            if type(version) is not int or g["state"] not in ACTIVE or not g["starts"] <= now < g["ends"]:
                raise ValueError("目标未运行或已结束。")
            if not authorized(c, self.s, g, allow_expired=True):
                raise PermissionError("来源授权已变更，请编辑后重新确认。")
            blocked = blocked_events(c, self.s, g)
            if blocked:
                event = args[0]
                if operation is goal_events.decide:
                    row = c.execute(
                        "SELECT event FROM agent_goal_drafts WHERE goal=? AND goal_version=? AND id=?",
                        (gid, version, args[0]),
                    ).fetchone()
                    event = row[0] if row else None
                if event in blocked:
                    raise PermissionError("相关教务来源登录已过期，请重新登录后核对。")
            result = operation(c, self.s, g, *args, now)
            goal_followups.sync(c, g, now, blocked=blocked)
            c.execute("UPDATE agent_goals SET updated=?,dirty=1 WHERE id=?", (now, gid))
            return result

    def decide(self, gid, version, draft_id, action):
        return self._review(gid, version, goal_events.decide, draft_id, action)

    def resolve(self, gid, version, event_id, event_version, evidence_id):
        if type(event_version) is not int:
            raise ValueError("事件版本无效。")
        return self._review(gid, version, goal_events.resolve, event_id, event_version, evidence_id)

    def view(self, c, g, *, full=False):
        gid = g["id"]
        data = {
            key: g[key]
            for key in (
                "id",
                "state",
                "version",
                "reason",
                "progress",
                "next_at",
                "interval",
                "runs",
                "changes",
                "unknown",
                "next_plan",
                "created",
                "updated",
            )
        }
        data.update(spec=public_spec(g["spec"]), pending=0, events=[], drafts=[], tasks=[], history=[])
        usage = c.execute(
            "SELECT requests FROM agent_run_usage WHERE bot=? AND owner=? AND job=? AND run=?",
            (*self.scope, gid, g["run"]),
        ).fetchone()
        data["gpt"] = usage[0] if usage else 0
        data["gpt_limit"] = run_limit(state(c, "agent_limits", f"{self.s.bot_qq}:{self.s.owner_qq}", {}))
        now = self.clock()
        valid = authorized(c, self.s, g, allow_expired=True)
        blocked = blocked_events(c, self.s, g) if valid else set()
        if not valid or blocked:
            data.update(progress="", next_plan="", changes=0)
        active = valid and g["state"] in ACTIVE and g["starts"] <= now < g["ends"]
        if active:
            counts = goal_events.counts(c, g, now, blocked)
            data["pending"] = counts["conflicts"] + counts["pending"]
        if full:
            run = c.execute(
                "SELECT tools,replans,elapsed,charged_at FROM agent_goal_runs WHERE goal=? AND run=?",
                (gid, g["run"]),
            ).fetchone()
            data.update(tools=0, replans=0, elapsed=0)
            if run:
                ongoing = max(0, min(now, g["until_at"]) - run["charged_at"]) if run["charged_at"] else 0
                data.update(tools=run["tools"], replans=run["replans"], elapsed=run["elapsed"] + ongoing)
            if valid:
                data.update(goal_events.detail(c, self.s, g, now, blocked=blocked))
                data["tasks"] = goal_followups.detail(c, g, now, blocked=blocked)
                if not active:
                    data["drafts"] = []
            sources = data["spec"]["sources"] + [
                dict(kind="link", target=link["id"]) for link in data["spec"]["links"]
            ]
            data["sources"] = [
                dict(
                    sources[r["idx"]],
                    status=r["reason"] or ("已检查" if r["checked"] else "待检查"),
                    failures=r["failures"],
                )
                for r in c.execute("SELECT * FROM agent_goal_sources WHERE goal=? ORDER BY idx", (gid,))
            ]
            data["history"] = _history(c, g, restricted=not valid or bool(blocked))
        return data

    def overview(self):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            goals = [
                self.view(c, decode(r))
                for r in c.execute(
                    "SELECT * FROM agent_goals WHERE bot=? AND owner=? ORDER BY updated DESC", self.scope
                )
            ]
            return dict(
                **settings(c, self.s),
                goals=goals,
                kinds=KINDS,
                accounts=patrol.accounts(self.s, self.db),
                projects=[
                    dict(row)
                    for row in c.execute(
                        "SELECT id,name FROM private_projects WHERE scope=? AND status='active' ORDER BY name",
                        (private_scope(self.s),),
                    )
                ]
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='private_projects'").fetchone()
                else [],
                links=goal_graph.options(c, self.s, self.db),
            )

    def detail(self, gid):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            return self.view(c, self.get(c, gid), full=True)

    def simulate(self, gid, version):
        # A conservative dry run can be computed from approved references alone.
        # No mailbox reads, browser cookies, leases, LLM reservations or notifications.
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            g = self.get(c, gid, version)
            now = self.clock()
            if g["state"] in TERMINAL or g["ends"] <= now or not authorized(c, self.s, g):
                raise ValueError("请先核对目标期限和来源授权。")
            spec = g["spec"]
            references = [
                patrol.NAMES.get(src["kind"], "项目资料") + " · " + (src.get("target") or "已授权范围")
                for src in spec["sources"]
            ]
            references.extend("独立任务 #" + x["id"] + " · 只读结果" for x in spec["links"])
            tasks = ["核对来源与上轮检查点", "汇总新证据并比对时间和适用范围"]
            tasks.append("有新的已核实事件时跟进后续变化，在截止前 48 小时按授权间隔巡查")
            for task in goal_followups.detail(c, g, now):
                if task["state"] == "pending":
                    tasks.append("继续 · " + task["title"])
            if any(src["kind"] == "ddl" for src in spec["sources"]):
                tasks.append("如有新截止时间或改期，核对 DDL 后生成待确认草稿")
            at = g["next_at"] or max(now, g["starts"])
            predicted, why, _ = schedule(spec, at, goal_events.deadlines(c, g, at))
            from .patrol_schedule import stamp

            reason = g["reason"] + "。按已有证据估计，本轮后 " + stamp(predicted) + " · " + why
            return dict(
                tools=references,
                tasks=tasks,
                notifications=["新通知、日期变动或待核对的分歧", "登录失效或连续三次来源失败"],
                next_at=at,
                reason=reason,
            )

    def claim(self):
        now = self.clock()
        sql = """SELECT * FROM agent_goals WHERE bot=? AND owner=? AND
         ((state NOT IN ('expired','done','cancelled') AND ends<=?) OR
          (state='queued' AND min(next_at,coalesce(review_at,next_at))<=?) OR (state='running' AND until_at<=?)) ORDER BY next_at LIMIT 1"""
        args = (*self.scope, now, now, now)
        with closing(self.db.connect()) as c:
            if not c.execute(sql, args).fetchone():
                return
        with self.db.transaction() as c:
            r = c.execute(sql, args).fetchone()
            if not r:
                return
            g = decode(r)
            gid = g["id"]
            if now >= g["ends"]:
                stop(c, g, "expired", "已到期，不自动续期", now)
                return
            if not authorized(c, self.s, g, allow_expired=True):
                stop(c, g, "paused", "授权已变化，请检查来源", now)
                return
            c.execute(
                "INSERT OR IGNORE INTO agent_goal_runs(goal,version,run,started) VALUES(?,?,?,?)",
                (gid, g["version"], g["run"], now),
            )
            run = c.execute(
                "SELECT * FROM agent_goal_runs WHERE goal=? AND run=?", (gid, g["run"])
            ).fetchone()
            if run["inflight"]:
                stop(c, g, "paused", "模型请求状态不明，请人工核对", now)
                return
            lost = min(now, g["until_at"]) - run["charged_at"] if run["charged_at"] else 0
            c.execute(
                "UPDATE agent_goal_runs SET elapsed=elapsed+?,charged_at=? WHERE goal=? AND run=?",
                (max(0, lost), now, gid, g["run"]),
            )
            c.execute(
                "UPDATE agent_goals SET state='running',lease=?,until_at=?,updated=? WHERE id=?",
                (secrets.token_hex(16), now + 90, now, gid),
            )
            claimed = self.get(c, gid)
            claimed["_model_revision"] = pins.recall(c, g["bot"], "goal", gid)
            return claimed

    @staticmethod
    def next_revision(c, g):
        pins.forget(c, g["bot"], "goal", g["id"])
        pins.remember(c, g["bot"], "goal", g["id"], revision=pins.freeze(c, g["bot"]))

    def finish(self, c, g, now, deadlines, progress, failures=0, next_override=0, partial=False):
        if not current(c, self.s, g, now):
            return
        self.next_revision(c, g)
        at, reason, interval = schedule(g["spec"], now, deadlines, failures=failures)
        if now < next_override < at:
            at, interval = next_override, (next_override - now) / 60
            reason = "按来源各自的计划补查到期项目"
        c.execute(
            """INSERT OR REPLACE INTO patrol_history VALUES(?,?,?,?,?,?,?)""",
            (g["id"], g["version"], g["run"], now, "partial" if failures or partial else "ok", progress, ""),
        )
        c.execute(
            """UPDATE agent_goal_runs SET elapsed=elapsed+max(0,?-charged_at),charged_at=0,finished=?,reason=?
          WHERE goal=? AND run=?""",
            (now, now, reason, g["id"], g["run"]),
        )
        c.execute(
            """UPDATE agent_goals SET state='queued',next_at=?,reason=?,progress=?,interval=?,lease='',until_at=0,
         runs=runs+1,run=run+1,last_check=?,updated=? WHERE id=?""",
            (at, reason, progress, interval, now, now, g["id"]),
        )
