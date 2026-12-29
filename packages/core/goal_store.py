"""Owner goals are distinct from fixed patrols. Only explicit approvals activate them."""

from __future__ import annotations

from contextlib import closing
import json
import math
import secrets

from . import agent_mode, owner_tools, patrol
from .agent_store import packed
from .goal_schedule import schedule, morning
from .personal_delivery import put, state
from .private_hybrid import clean, private_scope

KINDS = ["ddl", "health"]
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


def settings(c, s):
    return {"enabled": True, "revision": 0, **state(c, "goal_mode", private_scope(s), {})}


def decode(r):
    return dict(r, spec=json.loads(r["spec"]))


def authorized(c, s, g):
    try:
        patrol.require(c, s)
        spec = g["spec"]
        if not settings(c, s)["enabled"] or (g["bot"], g["owner"]) != (s.bot_qq, s.owner_qq):
            return False
        return all(allowed(c, s, src) for src in spec["sources"])
    except (KeyError, ValueError, TypeError):
        return False


def allowed(c, s, src):
    if src["generation"] != agent_mode.current(c, s)["revision"]:
        return False
    if src["kind"] == "health":
        return owner_tools._enabled(c, s, "health", src["revision"])
    return src["kind"] == "ddl" and state(c, "features", "ddl", s.ddl_enabled)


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
    return authorized(c, s, decode(r))


def stop(c, g, dest, reason, now):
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
    return {**spec, "sources": [dict(kind=x["kind"], target=x["target"]) for x in spec["sources"]]}


class Goals:
    def __init__(self, s, db, store):
        self.s, self.db, self.store = s, db, store
        self.scope = store.scope
        self.clock = store.clock
        db.execute_script(SCHEMA)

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
        if type(fast) != int or type(normal) != int or not 15 <= fast <= normal <= 1440:
            raise ValueError("间隔须为 15 至 1440 分钟，临近截止的间隔不能更长。")
        raw = params.get("sources")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 2 or params.get("links"):
            raise ValueError("请选择检查来源。")
        sources = []
        with closing(self.db.connect()) as c:
            patrol.require(c, self.s)
            for x in raw:
                if (
                    not isinstance(x, dict)
                    or set(x) - {"kind", "target"}
                    or x.get("target", "")
                    or x.get("kind") not in KINDS
                ):
                    raise ValueError("来源不在授权范围。")
                src = dict(kind=x["kind"], target="", generation=agent_mode.current(c, self.s)["revision"])
                if src["kind"] == "health":
                    src["revision"] = owner_tools.policy(c, self.s)["revision"]
                else:
                    src["access"] = 0
                if not allowed(c, self.s, src) or src in sources:
                    raise ValueError("该来源已关闭或重复。")
                sources.append(src)
        return dict(
            objective=field("objective"),
            condition=field("condition", "持续跟进至目标到期"),
            starts=start,
            ends=end,
            normal_minutes=normal,
            fast_minutes=fast,
            sources=sources,
            links=[],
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
                c.execute("DELETE FROM agent_goal_sources WHERE goal=?", (goal_id,))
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
                [(goal_id, i) for i in range(len(spec["sources"]))],
            )
            g = self.get(c, goal_id)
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
            if type(version) != int or a in TERMINAL:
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
                at = max(g["starts"], now)
                if action != "check" and g["last_check"]:
                    at = max(at, g["last_check"] + g["spec"]["fast_minutes"] * 60)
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
            return self.view(c, self.get(c, gid))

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
            "SELECT requests FROM agent_run_usage WHERE bot=? AND owner=? AND job=?", (*self.scope, gid)
        ).fetchone()
        data["gpt"] = usage[0] if usage else 0
        if full:
            data["sources"] = [
                dict(
                    data["spec"]["sources"][r["idx"]],
                    status=r["reason"] or ("已检查" if r["checked"] else "待检查"),
                    failures=r["failures"],
                )
                for r in c.execute("SELECT * FROM agent_goal_sources WHERE goal=? ORDER BY idx", (gid,))
            ]
            data["history"] = [
                dict(r)
                for r in c.execute(
                    """SELECT run,at,status,detail FROM patrol_history WHERE job=?
                AND version=? ORDER BY run DESC LIMIT 60""",
                    (gid, g["version"]),
                )
            ]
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
            return dict(**settings(c, self.s), goals=goals, kinds=KINDS, accounts=[], projects=[], links=[])

    def detail(self, gid):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            return self.view(c, self.get(c, gid), full=True)

    def claim(self):
        now = self.clock()
        sql = """SELECT * FROM agent_goals WHERE bot=? AND owner=? AND
         ((state NOT IN ('expired','done','cancelled') AND ends<=?) OR
          (state='queued' AND next_at<=?) OR (state='running' AND until_at<=?)) ORDER BY next_at LIMIT 1"""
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
            if not authorized(c, self.s, g):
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
            return self.get(c, gid)

    def finish(self, c, g, now, deadlines, progress, failures=0):
        if not current(c, self.s, g, now):
            return
        at, reason, interval = schedule(g["spec"], now, deadlines, failures=failures)
        c.execute(
            """INSERT OR REPLACE INTO patrol_history VALUES(?,?,?,?,?,?,?)""",
            (g["id"], g["version"], g["run"], now, "partial" if failures else "ok", progress, ""),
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
