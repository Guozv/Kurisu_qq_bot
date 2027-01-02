"""Owner-only durable jobs. A task version authorizes one exact definition."""

from __future__ import annotations
import json
import secrets
import re
import time
from contextlib import closing, nullcontext
from packages.core.model_center import pins
from packages.core.agent_schedule import describe_time, next_time
from packages.core.private_hybrid import clean
from packages.core.link_intent import normalize_link_url
from packages.core.search_evidence import network_forbidden, network_restrictions


def offline(text):
    return network_forbidden(text) or bool(
        re.search(
            r"(?:别|不要|禁止|不允许|无需|不许|不能|请勿|不得|不可)\s*(?:上网|联网|搜索|访问外网)", text
        )
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_jobs(
 id TEXT PRIMARY KEY, bot INTEGER NOT NULL, owner INTEGER NOT NULL, kind TEXT NOT NULL,
 title TEXT NOT NULL, spec TEXT NOT NULL, project_id INTEGER NOT NULL,
 memory_epoch INTEGER NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
 created REAL NOT NULL, updated REAL NOT NULL, next_at REAL NOT NULL,
 run INTEGER NOT NULL DEFAULT 1, lease TEXT DEFAULT '', until_at REAL DEFAULT 0,
 attempts INTEGER DEFAULT 0, tools INTEGER DEFAULT 0, replans INTEGER DEFAULT 0,
 elapsed REAL DEFAULT 0, started REAL DEFAULT 0, baseline TEXT DEFAULT '',
 reason TEXT DEFAULT '', notified INTEGER DEFAULT 0, resume_state TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS agent_due ON agent_jobs(bot,owner,state,next_at);
CREATE TABLE IF NOT EXISTS agent_steps(
 job TEXT,version INTEGER,run INTEGER,step TEXT,at REAL,result TEXT,
 PRIMARY KEY(job,version,run,step));
CREATE TABLE IF NOT EXISTS agent_branches(
 job TEXT NOT NULL REFERENCES agent_jobs(id) ON DELETE CASCADE,version INTEGER,run INTEGER,
 step TEXT,lease TEXT,state TEXT,updated REAL,
 PRIMARY KEY(job,version,run,step));
CREATE TABLE IF NOT EXISTS agent_commands(
 bot INTEGER,owner INTEGER,mid TEXT,task TEXT,receipt TEXT,created REAL,
 PRIMARY KEY(bot,owner,mid));
CREATE TABLE IF NOT EXISTS agent_reports(
 id TEXT PRIMARY KEY,bot INTEGER,owner INTEGER,job TEXT,version INTEGER,run INTEGER,
 created REAL,title TEXT,summary TEXT,body TEXT,sources TEXT,source_key TEXT,project_id INTEGER,
 remembered INTEGER DEFAULT 0,UNIQUE(job,version,run));
"""
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}$")
KINDS = {"research", "read", "watch", "github", "schedule"}
LABELS = {
    "queued": "已排队",
    "running": "执行中",
    "paused": "已暂停",
    "done": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
    "awaiting": "待确认",
}


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def definition(s, data):
    keys = {
        "title",
        "kind",
        "url",
        "additional",
        "repo",
        "event",
        "path",
        "keyword",
        "daily",
        "weekdays",
        "minutes",
        "query",
        "depth",
        "project_id",
        "parent_report",
    }
    if not isinstance(data, dict) or set(data) - keys:
        raise ValueError("任务字段无效")

    def field(k, n=180):
        v = data.get(k, "")
        if not isinstance(v, str) or len(v) > n or (v.strip() and not clean(v, s, limit=n, for_model=True)):
            raise ValueError("内容过长或含私密信息，请移除凭据后重试。")
        return v.strip()

    # References are server-generated hex IDs, never search terms or prompt data.
    parent = data.get("parent_report", "")
    if type(parent) is not str or (parent and not re.fullmatch(r"[a-f0-9]{20}", parent)):
        raise ValueError("报告编号无效。")
    kind = field("kind", 15)
    title = field("title", 800)
    if kind not in KINDS or not title:
        raise ValueError("请提供任务类型和明确目标。")
    if any(network_restrictions(v) & {"*", "public"} for v in (title, field("query", 300))):
        raise ValueError("任务要求禁止联网，无法创建公开检索任务。")
    recurring = kind in {"watch", "github", "schedule"}
    minutes = data.get("minutes", 0)
    daily = field("daily", 5)
    if type(minutes) is not int or (minutes != 0 and not 5 <= minutes <= 43200):
        raise ValueError("检查间隔应为 5 到 43200 分钟。")
    if daily and (minutes or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily)):
        raise ValueError("请指定单一北京时间，例如 08:30。")
    days = data.get("weekdays", [])
    if (
        type(days) is not list
        or len(days) > 7
        or (days and not daily)
        or any(type(d) is not int or not 0 <= d <= 6 for d in days)
        or len(set(days)) != len(days)
    ):
        raise ValueError("请为固定时间选择有效的星期。")
    if not recurring and (minutes or daily):
        raise ValueError("请使用定时任务设置重复执行。")
    if recurring and not daily and not minutes:
        minutes = 30
    url = field("url", 2048)
    if url:
        try:
            url = normalize_link_url(url)
        except ValueError:
            raise ValueError("只支持不带私人凭据的公开网址。") from None
    other = data.get("additional", [])
    if not isinstance(other, list) or len(other) > 4 or (other and kind != "read"):
        raise ValueError("一次最多整理五份原文，仅限单次阅读任务。")
    additional = []
    for address in other:
        if (
            not isinstance(address, str)
            or len(address) > 2048
            or not clean(address, s, limit=2048, for_model=True)
        ):
            raise ValueError("请检查附加来源网址。")
        value = normalize_link_url(address)
        if value != url and value not in additional:
            additional.append(value)
    repo = field("repo", 200)
    event = field("event", 25) or "release"
    path = field("path", 300)
    query = field("query", 300)
    if re.search(r"(?i)群号|微信号?|QQ号|手机号|邮箱|身份证|住址|联系人|@|(?:\d[ ().-]*){7,}", query):
        raise ValueError("请移除公开检索词中的私人联系方式。")
    if kind == "github":
        if url or query:
            raise ValueError("GitHub 监控只接受仓库目标。")
        if (
            not REPO.fullmatch(repo)
            or ".." in repo
            or event not in {"release", "tag", "file", "breaking", "major", "keyword"}
        ):
            raise ValueError("请确认 GitHub 公开仓库和监控类型。")
        if event == "file" and (not path or path.startswith("/") or ".." in path.split("/")):
            raise ValueError("请提供仓库内文件路径。")
        if event == "keyword" and not field("keyword", 80):
            raise ValueError("请提供关键词。")
    elif repo or path or (url and query):
        raise ValueError("请只指定一种来源，网址或公开搜索词。")
    elif kind == "read" and not url:
        raise ValueError("阅读任务需要网址。")
    elif not url and not query:
        raise ValueError("请提供可公开搜索的关键词或网址。")
    if "depth" in data and (kind not in ("research", "read") or data["depth"] not in ("standard", "team")):
        raise ValueError("仅单次调研或阅读支持指定核验方式。")
    return {
        **({"depth": data["depth"]} if "depth" in data else {}),
        "title": title,
        "kind": kind,
        "minutes": minutes,
        "daily": daily,
        "weekdays": sorted(days),
        "parent_report": parent,
        "url": url,
        "additional": additional,
        "repo": repo,
        "event": event,
        "path": path,
        "keyword": field("keyword", 80),
        "query": query,
    }


def describe(spec):
    if spec["kind"] == "patrol":
        from .patrol import describe as summary
        return summary(spec)
    if spec["kind"] == "workflow":
        from .patrol_schedule import stamp
        when = stamp(spec["due"]) + "（北京时间）" if spec.get("due") else ""
        return when + "单次 · " + "、".join(spec["tools"])
    if not spec["daily"] and not spec["minutes"]:
        return "单次 · " + "、".join([spec["url"] or spec["query"], *spec.get("additional", [])])
    interval = describe_time(spec)
    target = spec["repo"] if spec["kind"] == "github" else (spec["url"] or spec["query"])
    extra = " ".join(filter(None, [spec["event"] if spec["repo"] else "", spec["path"], spec["keyword"]]))
    return f"{interval} · {target} {extra}".strip()


class Stale(Exception):
    pass


class JobStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.s, self.db, self.clock = settings, db, clock
        self.scope = (settings.bot_qq, settings.owner_qq)
        if not all(self.scope) or self.scope[0] == self.scope[1]:
            raise ValueError("需配置独立的机器人和主人账号。")
        from packages.core.workflow_state import TABLE

        from .patrol import SCHEMA as PATROL
        db.execute_script(SCHEMA + TABLE + PATROL)

    def _job(self, c, identifier):
        row = c.execute(
            "SELECT * FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND kind!='goal'", (*self.scope, identifier)
        ).fetchone()
        if not row:
            raise ValueError("任务不存在。")
        return dict(row)

    def get(self, identifier):
        with closing(self.db.connect()) as c:
            return self._job(c, identifier)

    def receipt(self, mid):
        if not mid:
            return None
        with closing(self.db.connect()) as c:
            row = c.execute(
                "SELECT receipt FROM agent_commands WHERE bot=? AND owner=? AND mid=?",
                (*self.scope, str(mid)),
            ).fetchone()
            return row[0] if row else None

    def create(self, params, *, epoch, mid, project=0, plan=None, conn=None):
        # Browser/model JSON uses definition() and cannot construct a server grant.
        spec = plan.summary() if plan is not None else definition(self.s, params)
        if not mid or type(project) is not int or project < 0:
            raise ValueError("请明确项目或重新发送委托。")
        now = self.clock()
        identifier = secrets.token_hex(5)
        state = "awaiting" if spec["minutes"] or spec["daily"] else "queued"
        due = spec.get("due") or now
        if due < now:
            raise ValueError("预约时间已过，请选择新的北京时间。")
        text = f"任务 #{identifier} · {spec['title']}"
        if state == "awaiting":
            text += f"\n{describe(spec)}\n回复「确认任务 {identifier} 1」后启动。"
        elif due > now:
            text += f"\n{describe(spec)}\n已加入后台队列，到时开始，完成后通知你。"
        else:
            text += "\n已加入后台队列，完成后通知你。"
        with (self.db.transaction() if conn is None else nullcontext(conn)) as c:
            previous = c.execute(
                "SELECT receipt FROM agent_commands WHERE bot=? AND owner=? AND mid=?",
                (*self.scope, str(mid)),
            ).fetchone()
            if previous:
                return previous[0]
            if (
                spec["parent_report"]
                and not c.execute(
                    "SELECT 1 FROM agent_reports WHERE id=? AND bot=? AND owner=? AND project_id=?",
                    (spec["parent_report"], *self.scope, project),
                ).fetchone()
            ):
                raise ValueError("原报告已不可用。")
            c.execute(
                "INSERT INTO agent_jobs(id,bot,owner,kind,title,spec,project_id,memory_epoch,state,created,updated,next_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    *self.scope,
                    spec["kind"],
                    spec["title"],
                    packed(spec),
                    project,
                    epoch,
                    state,
                    now,
                    now,
                    due,
                ),
            )
            if state == "queued":
                pins.remember(c, self.scope[0], "job", identifier)
            if plan is not None:
                if not plan.valid(c, self.s):
                    raise ValueError("任务所需工具已关闭或来源不可用，请检查工具与权限。")
                plan.bind(c, identifier)
            c.execute(
                "INSERT INTO agent_commands VALUES(?,?,?,?,?,?)",
                (*self.scope, str(mid), identifier, text, now),
            )
        return text

    def control(self, identifier, action, version, *, mid=None, changes=None, confirmed_unknown=False):
        now = self.clock()
        with self.db.transaction() as c:
            if mid and (prev := self.receipt(mid)):
                return prev
            job = self._job(c, identifier)
            if type(version) is not int or version != job["version"]:
                raise ValueError("任务已更新，请重新查看当前规则。")
            state = job["state"]
            spec = json.loads(job["spec"])
            if job["kind"] == "workflow" and action == "edit":
                raise ValueError("请取消任务并重新发送完整委托，避免扩大旧任务授权。")
            reset = False
            due = now
            patrol = job["kind"] == "patrol"
            if patrol:
                from .patrol import due as patrol_due
                due = patrol_due(self, c, spec, action, job, now)
            if action == "run_now" and patrol:
                c.execute("UPDATE agent_jobs SET next_at=? WHERE id=?", (now, identifier))
                return "已安排立即检查。"
            if action == "approve" and state == "awaiting":
                if now - job["updated"] > 86400:
                    raise ValueError("审批已过期，请重新编辑规则。")
                dest = "queued"
                if not patrol:
                    due = next_time(spec, now, initial=True)
            elif action == "pause" and state in ("queued", "running"):
                dest = "paused"
            elif action == "resume" and state == "paused":
                dest = "queued"
            elif action == "cancel" and state in {"queued", "running", "paused", "awaiting", "failed"}:
                dest = "cancelled"
            elif action == "retry" and state == "failed":
                dest = "queued"
                reset = True
            elif (
                action == "edit"
                and state not in {"done", "cancelled"}
                and isinstance(changes, dict)
                and changes
            ):
                if set(changes) - {
                    "title",
                    "minutes",
                    "daily",
                    "weekdays",
                    "keyword",
                    "query",
                    "url",
                    "additional",
                    "repo",
                    "path",
                    "event",
                }:
                    raise ValueError("不支持修改该字段。")
                if "minutes" in changes and changes["minutes"] and "daily" not in changes:
                    changes = {**changes, "daily": "", "weekdays": []}
                if "daily" in changes and changes["daily"] and "minutes" not in changes:
                    changes = {**changes, "minutes": 0}
                spec = definition(self.s, {**spec, **changes})
                dest = "awaiting"
                reset = True
            else:
                raise ValueError("当前状态不支持此操作。")
            version += 1
            elapsed = job["elapsed"] + max(0, now - job["started"]) if state == "running" else job["elapsed"]
            reason = ""
            if job["kind"] == "workflow":
                due = max(now, spec.get("due", 0))
                if dest == "cancelled":
                    c.execute("DELETE FROM workflow_inputs WHERE job=?", (identifier,))
                else:
                    row = c.execute("SELECT cache FROM workflow_inputs WHERE job=?", (identifier,)).fetchone()
                    cache = json.loads(row[0]) if row else {}
                    unknown = bool(
                        cache.get("workflow_inflight")
                        or cache.get("reading_inflight")
                        or job["reason"] in ("uncertain", "interrupted")
                    )
                    if action == "pause" and unknown:
                        reason = "interrupted"
                    if action in ("resume", "retry"):
                        from .workflow_state import load

                        if not load(c, self.s, identifier):
                            raise ValueError("任务资料或授权已失效，请重新指定来源。")
                        if unknown and confirmed_unknown is not True:
                            raise ValueError("上次请求的结果尚未核实。请在任务中心确认后再继续。")
                        cache.pop("workflow_inflight", None)
                        cache.pop("reading_inflight", None)
                        if reset:
                            c.execute("DELETE FROM workflow_outputs WHERE job=?", (identifier,))
                            c.execute(
                                "UPDATE workflow_inputs SET cache='{}',result='{}' WHERE job=?", (identifier,)
                            )
                        else:
                            # Permit a fresh verification without re-reading valid
                            # evidence or resetting this run's durable GPT budget.
                            for step in ("advice-0", "advice-1"):
                                if step in cache and not cache[step]:
                                    del cache[step]
                                    c.execute(
                                        "DELETE FROM agent_steps WHERE job=? AND run=? AND step=?",
                                        (identifier, job["run"], step),
                                    )
                            c.execute(
                                "UPDATE workflow_inputs SET cache=? WHERE job=?", (packed(cache), identifier)
                            )
            # Pause/resume keeps the original run and its evidence. A replacement is a new queue entry.
            if action in ("edit", "cancel"):
                pins.forget(c, self.scope[0], "job", identifier)
            elif action in ("approve", "retry"):
                pins.remember(c, self.scope[0], "job", identifier)
            if reset or dest == "cancelled":
                c.execute("DELETE FROM agent_steps WHERE job=?", (identifier,))
            else:
                c.execute(
                    "UPDATE agent_steps SET version=? WHERE job=? AND version=? AND run=?",
                    (version, identifier, version - 1, job["run"]),
                )
            c.execute(
                """UPDATE agent_jobs SET version=?,state=?,updated=?,next_at=?,lease='',until_at=0,
                         title=?,spec=?,attempts=0,elapsed=?,started=0,tools=?,replans=?,baseline=?,reason=?
                         WHERE id=?""",
                (
                    version,
                    dest,
                    now,
                    due,
                    spec["title"],
                    packed(spec),
                    0 if reset else elapsed,
                    0 if reset else job["tools"],
                    0 if reset else job["replans"],
                    "" if reset else job["baseline"],
                    reason,
                    identifier,
                ),
            )
            text = f"任务 #{identifier} {LABELS[dest]}。"
            if dest == "awaiting":
                text += (
                    f"\n{spec['title']}\n{describe(spec)}\n回复「确认任务 {identifier} {version}」后启动。"
                )
            if mid:
                c.execute(
                    "INSERT INTO agent_commands VALUES(?,?,?,?,?,?)",
                    (*self.scope, str(mid), identifier, text, now),
                )
            return text

    def claim(self):
        now = self.clock()
        with closing(self.db.connect()) as c:
            if not c.execute(
                "SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND ((state='queued' AND next_at<=?) OR (state='running' AND until_at<=?)) LIMIT 1",
                (*self.scope, now, now),
            ).fetchone():
                return
        with self.db.transaction() as c:
            row = c.execute(
                """SELECT id FROM agent_jobs WHERE bot=? AND owner=? AND ((state='queued' AND next_at<=?)
                OR (state='running' AND until_at<=?)) ORDER BY CASE
                  WHEN next_at<=? THEN -1 WHEN kind='research' THEN 0 WHEN kind='read' THEN 1 ELSE 2 END,
                  next_at,created,id LIMIT 1""",
                (*self.scope, now, now, now - 300),
            ).fetchone()
            if not row:
                return
            job = self._job(c, row[0])
            token = secrets.token_hex(16)
            if job["state"] == "running":
                job["elapsed"] += max(0, min(job["until_at"], now) - job["started"])
            c.execute(
                "UPDATE agent_jobs SET lease=?,until_at=?,updated=?,started=?,state='running',elapsed=? WHERE id=?",
                (token, now + 90, now, now, job["elapsed"], job["id"]),
            )
            claimed = self._job(c, job["id"])
            claimed["_model_revision"] = pins.recall(c, self.scope[0], "job", job["id"])
            if claimed["kind"] == "workflow" and claimed["_model_revision"]:
                # Persist the partition before the first in-flight marker. A crash can
                # leave only that marker, which must still require operator confirmation.
                c.execute(
                    "UPDATE workflow_inputs SET cache=json_set(cache,'$._model_run',json_array(?,?)) "
                    "WHERE job=? AND cache='{}'",
                    (claimed["run"], claimed["_model_revision"], claimed["id"]),
                )
            return claimed

    def current(self, job, conn=None):
        if conn is None:
            with closing(self.db.connect()) as c:
                return self.current(job, c)
        return bool(
            conn.execute(
                """SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND version=?
            AND lease=? AND state='running' AND until_at>?""",
                (*self.scope, job["id"], job["version"], job["lease"], self.clock()),
            ).fetchone()
        )

    def require(self, job, c):
        if not self.current(job, c):
            raise Stale

    def renew(self, job):
        now = self.clock()
        with self.db.transaction() as c:
            self.require(job, c)
            c.execute("UPDATE agent_jobs SET until_at=? WHERE id=?", (now + 90, job["id"]))
            if not job["notified"] and now - job["started"] + job["elapsed"] >= (
                15 if job["kind"] == "workflow" else 600
            ):
                count = c.execute(
                    "SELECT count(*) FROM agent_steps WHERE job=? AND version=? AND run=?",
                    (job["id"], job["version"], job["run"]),
                ).fetchone()[0]
                from packages.core.document_workflow import progress
                if progress(c, self, job, now):
                    return
                if count or job["kind"] == "workflow":
                    self.db.enqueue(
                        f"agentprogress:{job['id']}:{job['version']}:{job['run']}",
                        "private",
                        self.scope[1],
                        f"任务 #{job['id']} 已完成 {count} 步，正在继续核对资料。"
                        if count
                        else f"任务 #{job['id']} 正在规划执行步骤。",
                        now + 300,
                        c,
                    )
                    c.execute("UPDATE agent_jobs SET notified=1 WHERE id=?", (job["id"],))
                    job["notified"] = 1

    @staticmethod
    def _step_key(job, key):
        # Keep legacy rows addressable. New checkpoints also belong to exactly one frozen route.
        revision = job.get("_model_revision", 0)
        return f"model:{revision}:{key}" if revision else key

    def step(self, job, key):
        with closing(self.db.connect()) as c:
            self.require(job, c)
            row = c.execute(
                "SELECT result FROM agent_steps WHERE job=? AND version=? AND run=? AND step=?",
                (job["id"], job["version"], job["run"], self._step_key(job, key)),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def branch(self, job, name, status):
        with self.db.transaction() as c:
            self.require(job, c)
            c.execute(
                """INSERT OR REPLACE INTO agent_branches VALUES(?,?,?,?,?,?,?)""",
                (job["id"], job["version"], job["run"], name, job["lease"], status, self.clock()),
            )

    def start_step(self, job, *, replan=False):
        with self.db.transaction() as c:
            self.require(job, c)
            if not c.execute(
                """UPDATE agent_jobs SET tools=tools+1,replans=replans+? WHERE id=? AND tools<20
                AND replans+?<=3""",
                (int(replan), job["id"], int(replan)),
            ).rowcount:
                raise ValueError("已达到任务执行上限")

    def checkpoint(self, job, key, result):
        with self.db.transaction() as c:
            self.require(job, c)
            c.execute(
                "INSERT OR IGNORE INTO agent_steps VALUES(?,?,?,?,?,?)",
                (job["id"], job["version"], job["run"], self._step_key(job, key), self.clock(), packed(result)),
            )

    def finish(self, job, report=None, *, baseline=None, reason="", budget=False):
        from packages.core.personal_delivery import queue_report

        now = self.clock()
        spec = json.loads(job["spec"])
        elapsed = job["elapsed"] + now - job["started"]
        repeated = bool(spec.get("daily") or spec.get("minutes") or spec.get("schedule"))
        retry = bool(
            reason
            and job["attempts"] < 2
            and elapsed < 1800
            and job["tools"] < 20
            and reason not in ("invalid", "insufficient", *CLARIFY)
        )
        with self.db.transaction() as c:
            self.require(job, c)
            if (
                report
                and spec.get("parent_report")
                and not c.execute(
                    "SELECT 1 FROM agent_reports WHERE id=? AND bot=? AND owner=? AND project_id=?",
                    (spec["parent_report"], *self.scope, job["project_id"]),
                ).fetchone()
            ):
                raise Stale
            key = f"{job['id']}:{job['version']}:{job['run']}"
            reading = job["kind"]=="workflow" and reason and c.execute(
                "SELECT 1 FROM workflow_inputs WHERE job=? AND json_extract(plan,'$.reading.token') IS NOT NULL",
                (job["id"],)
            ).fetchone()
            if job["kind"] == "workflow" and (budget or reason=="run_limit"):
                c.execute("UPDATE workflow_inputs SET cache=json_remove(cache,'$.reading_inflight','$.workflow_inflight') WHERE job=?", (job["id"],))
            if reason in ("run_limit", "gpt_offline") or (reading and not budget):
                c.execute(
                    """UPDATE agent_jobs SET state='paused',lease='',until_at=0,elapsed=?,updated=?,reason=? WHERE id=?""",
                    (elapsed,now,reason,job["id"]),
                )
                if job["kind"] == "workflow":
                    from packages.core.document_workflow import progress
                    progress(c,self,job,now)
                return
            if budget or retry:
                wait = next_time({"daily": "00:00"}, now) if budget else now + 60 * (1 + job["attempts"])
                c.execute(
                    """UPDATE agent_jobs SET state='queued',lease='',until_at=0,elapsed=?,attempts=attempts+?,
                          next_at=?,updated=?,reason=? WHERE id=?""",
                    (elapsed, int(not budget), wait, now, reason, job["id"]),
                )
                if job["kind"] == "workflow" and budget:
                    from packages.core.document_workflow import progress
                    progress(c,self,job,now)
                return
            if report and job["kind"] == "workflow":
                from packages.core.workflow_state import outcome

                outcome(c, self.s, self.db, job, key, report)
            elif report:
                rid = secrets.token_hex(10)
                c.execute(
                    """INSERT INTO agent_reports(id,bot,owner,job,version,run,created,title,summary,body,sources,source_key,project_id)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rid,
                        *self.scope,
                        job["id"],
                        job["version"],
                        job["run"],
                        now,
                        job["title"],
                        report["summary"],
                        report["body"],
                        packed(report["sources"]),
                        key,
                        job["project_id"],
                    ),
                )
                queue_report(
                    self.s,
                    self.db,
                    c,
                    key=key,
                    title=job["title"][:80],
                    summary=report["summary"],
                    body=report["body"],
                    job_id=job["id"],
                    version=job["version"],
                    link=f"管理网页 → 个人助手 → 研究报告 #{rid}",
                )
            elif reason and (
                not repeated
                or not c.execute(
                    "SELECT 1 FROM outbox WHERE dedupe_key LIKE ? AND created_at>?",
                    (f"agentfailure:{job['id']}:{job['version']}:%", now - 86400),
                ).fetchone()
            ):
                self.db.enqueue(
                    "agentfailure:" + key,
                    "private",
                    self.scope[1],
                    f"任务 #{job['id']} 未完成，{reason_text(reason)}。请在任务中心查看。",
                    now + 86400,
                    c,
                )
            dest = "queued" if repeated else ("failed" if reason else "done")
            pins.forget(c, self.scope[0], "job", job["id"])
            if repeated:
                pins.remember(c, self.scope[0], "job", job["id"], revision=pins.freeze(c, self.scope[0]))
            c.execute(
                """UPDATE agent_jobs SET state=?,lease='',until_at=0,run=run+1,next_at=?,updated=?,
                tools=0,attempts=0,replans=0,notified=0,elapsed=0,reason=?,baseline=? WHERE id=?""",
                (
                    dest,
                    next_time(spec, now) if job["kind"] != "patrol" else now,
                    now,
                    reason,
                    job["baseline"] if baseline is None or reason else baseline,
                    job["id"],
                ),
            )


CLARIFY = {
    "section_many": "无法唯一确认章节，请分别指定每份文件的章节名称或实际页码",
    "section_conflict": "指定页码与目标身份不一致，请先核对原件页码及所属项目",
    "mail_error": "请在邮件中心检查邮箱授权、正文及附件解析状态",
    "mail_many": "有多封匹配邮件，请指定更精确的主题，或明确使用最新一封",
    "no_mail": "在指定 Gmail 搜索范围内未找到邮件，请核对搜索条件",
    "attachment_many": "匹配邮件有多个附件，请在邮件中心选择目标文件后再指定文件编号",
    "no_attachment": "匹配邮件中没有可读取的附件，请检查原邮件",
}


def reason_text(reason):
    return {
        **CLARIFY,
        "hub_expired": "教务登录过期，请在「账号连接」中重新扫码。",
        "connect": "GPT 连接中断，已保留进度",
        "rate_limit": "GPT 暂时限流，已保留进度",
        "uncertain": "GPT 请求是否完成尚不明确，请核对后再继续",
        "quota": "GPT 额度不足，请检查额度后恢复",
        "auth": "请检查 GPT 登录授权后恢复",
        "certificate": "GPT 安全连接校验未通过，请检查网络",
        "interrupted": "上次模型请求被中断，核对后再继续",
        "budget": "已达到后台请求上限",
        "run_limit": "已达单任务 GPT 请求上限，请调整限额后恢复",
        "gpt_offline": "GPT 暂不可用，已保存进度，请稍后恢复",
        "insufficient": "缺少可验证的证据，请核对范围或补充具体要求",
        "timeout": "执行超时",
        "invalid": "请检查任务参数或内容格式",
        "service": "模型或数据源暂不可用",
        "source": "未能核验公开来源",
    }.get(reason, "请重试或检查数据源")


def allowed_notice(settings, db, row):
    if row["target_kind"] != "private" or row["target_id"] != settings.owner_qq:
        return False
    try:
        kind, task, version, run = row["dedupe_key"].split(":")
        with closing(db.connect()) as c:
            job = c.execute(
                "SELECT state,version,run,reason,kind FROM agent_jobs WHERE id=? AND bot=? AND owner=?",
                (task, settings.bot_qq, settings.owner_qq),
            ).fetchone()
            if not job or int(version) != job["version"]:
                return False
            if kind == "agentprogress":
                return job["state"] == "running" and job["run"] == int(run)
            return (
                kind == "agentfailure"
                and (job["state"] in {"queued", "failed"} or job["kind"] == "patrol" and job["state"] == "paused")
                and bool(job["reason"])
                and job["run"] == int(run) + 1
            )
    except (ValueError, TypeError):
        return False
