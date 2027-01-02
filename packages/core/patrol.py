"""Owner schedules use the existing job lease, version, approval and delivery boundaries."""

from __future__ import annotations

import json
import re
import secrets
import time
from contextlib import closing
from datetime import date

from packages.core.model_center import pins
from . import agent_mode, mail_reader, owner_tools, patrol_schedule as timing
from .agent_metrics import MAX_REQUESTS
from .agent_store import packed, offline
from .personal_delivery import route, state
from .private_hybrid import clean

SCHEMA = """
CREATE TABLE IF NOT EXISTS patrol_history(
 job TEXT NOT NULL REFERENCES agent_jobs(id) ON DELETE CASCADE, version INTEGER,run INTEGER,
 at REAL, status TEXT,detail TEXT,token TEXT,PRIMARY KEY(job,version,run));
CREATE TABLE IF NOT EXISTS patrol_requests(
 id TEXT PRIMARY KEY,bot INTEGER,owner INTEGER,expires REAL,op TEXT,args TEXT,status TEXT,result TEXT);
CREATE INDEX IF NOT EXISTS patrol_pending ON patrol_requests(bot,owner,status,expires);
CREATE TABLE IF NOT EXISTS patrol_pending_events(
 job TEXT NOT NULL REFERENCES agent_jobs(id) ON DELETE CASCADE,
 version INTEGER NOT NULL,source INTEGER NOT NULL,event TEXT NOT NULL,
 expires REAL NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(job,version,source,event));
CREATE INDEX IF NOT EXISTS patrol_event_expiry ON patrol_pending_events(expires);
CREATE TRIGGER IF NOT EXISTS patrol_drop_events AFTER UPDATE OF version,state ON agent_jobs
WHEN OLD.kind='patrol' AND (OLD.version!=NEW.version OR NEW.state IN ('cancelled','paused','done'))
BEGIN DELETE FROM patrol_pending_events WHERE job=OLD.id; END;

"""
DDL_DAYS = {"today": "执行当天", "tomorrow": "执行次日", "day_after": "执行后天"}
MODES = {"report": "定时汇总", "watch": "变化巡查", "remind": "定时提醒"}
NAMES = {
    "gmail": "Gmail",
    "ddl": "个人 DDL",
    "health": "机器人运行状态",
    "web": "网页",
    "search": "公开搜索",
    "github": "GitHub",
    "papers": "论文",
    "site": "教务",
}
SITES = {"notice": "教学通知", "timetable": "个人课表", "exam": "考试安排", "grade": "成绩", "credit": "学分"}
DEFAULT = {
    "web": 30,
    "search": 360,
    "github": 60,
    "papers": 360,
    "gmail": 30,
    "ddl": 15,
    "health": 5,
    "site": 30,
}


def require(c, s):
    if (
        not route(c, s)
        or not state(c, "features", "personal_agent", True)
        or not agent_mode.current(c, s)["enabled"]
    ):
        raise ValueError("个人助手或多步执行已关闭。")


def accounts(s, db):
    from . import site_reader

    return [dict(r, id=r["account"], name="教务 · " + r["account"][-5:]) for r in site_reader.accounts(s, db)]


def authorized(c, s, db, spec):
    try:
        require(c, s)
        if (
            spec.get("revision") != owner_tools.policy(c, s)["revision"]
            or spec.get("generation") != agent_mode.current(c, s)["revision"]
        ):
            return False
        for src in spec["sources"]:
            k = src["kind"]
            if k == "site":
                from . import site_reader

                if not site_reader._valid(c, s, src):
                    return False
            elif k == "gmail":
                if mail_reader.current(c, s) != (s.bot_qq, s.owner_qq, src["mailbox"]):
                    return False
            elif k == "ddl":
                if not state(c, "features", "ddl", s.ddl_enabled):
                    return False
            elif k in ("health", "github", "papers"):
                if not owner_tools._enabled(c, s, k):
                    return False
            elif not state(c, "features", "linkreader", s.linkreader_enabled) or (
                k == "search" and not state(c, "features", "websearch", s.websearch_enabled)
            ):
                return False
        return True
    except (ValueError, KeyError, TypeError):
        return False


def validate(s, db, params, now=None):
    now = time.time() if now is None else now
    if type(params) is not dict or set(params) - {
        "template",
        "title",
        "mode",
        "condition",
        "sources",
        "immediate",
        "schedule",
    }:
        raise ValueError("请核对任务字段。")

    def field(v, n):
        if not isinstance(v, str) or len(v) > n or v and not clean(v, s, limit=n):
            raise ValueError("内容过长或含凭据。")
        return v.strip()

    title = field(params.get("title"), 800)
    condition = field(params.get("condition", ""), 350)
    mode = field(params.get("mode"), 10)
    immediate = params.get("immediate", False)
    inputs = params.get("sources", [])
    if (
        not title
        or mode not in MODES
        or type(immediate) is not bool
        or type(inputs) is not list
        or len(inputs) > 5
        or bool(inputs) == (mode == "remind")
    ):
        raise ValueError("请提供任务名和一至五个来源，纯提醒请移除来源。")
    schedule = timing.normalize(params.get("schedule"), now)
    if mode == "watch" and schedule["once"]:
        raise ValueError("单次执行请选择定时汇总。")
    sources = []
    with closing(db.connect()) as c:
        require(c, s)
        for src in inputs:
            if not isinstance(src, dict) or not isinstance(src.get("kind"), str) or src["kind"] not in NAMES:
                raise ValueError("不支持此来源。")
            k = src["kind"]
            if k in ("web", "github", "papers", "search", "gmail", "site") and offline(
                title + " " + condition
            ):
                raise ValueError("本次要求禁止联网。")
            if k in ("web", "github", "papers", "search"):
                from . import patrol_public

                item = patrol_public.validate(src)
            elif k == "site":
                from . import site_reader

                item = site_reader.validate(s, db, src)
            elif k == "gmail":
                box = mail_reader.current(c, s)
                query = field(src.get("target"), 300)
                if not box or not box[2] or not query or re.search(r"[\x00-\x1f]|https?://", query, re.I):
                    raise ValueError("请确认 Gmail 只读授权并填写筛选条件。")
                item = dict(kind=k, target=query, mailbox=box[2])
            elif k == "ddl":
                day = field(src.get("target", ""), 10)
                if (
                    day
                    and day not in DDL_DAYS
                    and (
                        not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
                        or date.fromisoformat(day).isoformat() != day
                    )
                ):
                    raise ValueError("请选择有效的 DDL 查询日期。")
                item = dict(kind=k, target=day)
            else:
                status = src.get("target", "")
                if status not in ("", "abnormal"):
                    raise ValueError("请选择有效的健康状态条件。")
                item = dict(kind=k, target=status)
            if item not in sources:
                sources.append(item)
        spec = dict(
            kind="patrol",
            title=title,
            condition=condition,
            mode=mode,
            schedule=schedule,
            immediate=immediate,
            sources=sources,
            revision=owner_tools.policy(c, s)["revision"],
            generation=agent_mode.current(c, s)["revision"],
        )
        if "template" in params:
            from . import transfer_watch

            spec["template"] = params["template"]
            if visible(spec) != transfer_watch.params(now):
                raise ValueError("请核对强基转段巡查的栏目、时间与通知条件。")
        if not authorized(c, s, db, spec):
            raise ValueError("所需工具未开启或账号授权已失效。")
    return spec


def visible(spec):
    out = {k: spec[k] for k in ("title", "condition", "mode", "schedule", "immediate")}
    if "template" in spec:
        out["template"] = spec["template"]
    out["sources"] = [{k: v for k, v in src.items() if k != "mailbox"} for src in spec["sources"]]
    return out


def describe(spec):
    items = []
    for src in spec["sources"]:
        k = src["kind"]
        target = src["target"]
        if k == "ddl":
            target = DDL_DAYS.get(target, target) or "全部在办"
        if k == "health" and target == "abnormal":
            target = "仅异常"
        if k == "site":
            target = SITES[target] + " · " + src["account"][-5:]
        items.append(
            " ".join(filter(None, [NAMES[k], target, src.get("event"), src.get("keyword"), src.get("path")]))
        )
    how = (
        "到点发送"
        if spec["mode"] != "watch"
        else "首次建档，变化即发"
        if spec["immediate"]
        else "首次建档，有变化才发，夜间延至 08:00"
    )
    return "\n".join(
        filter(
            None,
            [MODES[spec["mode"]] + " · " + timing.describe(spec["schedule"]), *items, spec["condition"], how],
        )
    )


def preview(spec, now):
    n = sum(src["kind"] == "search" for src in spec["sources"])
    return dict(
        spec=visible(spec),
        description=describe(spec),
        times=timing.upcoming(spec["schedule"], now),
        estimate=f"每轮公开搜索 {n} 项，固定来源无变化时免分析。每轮最多请求 GPT {MAX_REQUESTS} 次，受已设额度限制。",
    )


def save(store, params, mid, *, identifier=None, version=None, project=0, epoch=0):
    now = store.clock()
    if not mid:
        raise ValueError("缺少操作编号。")
    if prev := store.receipt(mid):
        return prev
    spec = validate(store.s, store.db, params, now)
    with store.db.transaction() as c:
        if prev := c.execute(
            "SELECT receipt FROM agent_commands WHERE bot=? AND owner=? AND mid=?", (*store.scope, mid)
        ).fetchone():
            return prev[0]
        if not authorized(c, store.s, store.db, spec):
            raise ValueError("授权已改变。")
        once = spec["schedule"]["once"]
        dest = "queued" if once and identifier is None else "awaiting"
        if identifier is None:
            identifier = secrets.token_hex(5)
            version = 1
            c.execute(
                """INSERT INTO agent_jobs(id,bot,owner,kind,title,spec,project_id,memory_epoch,state,created,updated,next_at)
            VALUES(?,?,?,'patrol',?,?,?,?,?,?,?,?)""",
                (
                    identifier,
                    *store.scope,
                    spec["title"],
                    packed(spec),
                    project,
                    epoch,
                    dest,
                    now,
                    now,
                    once or now,
                ),
            )
        else:
            job = store._job(c, identifier)
            if (
                job["kind"] != "patrol"
                or type(version) is not int
                or job["version"] != version
                or job["state"] in ("cancelled", "done")
            ):
                raise ValueError("任务已变更，请刷新。")
            version += 1
            c.execute(
                """UPDATE agent_jobs SET title=?,spec=?,version=?,state='awaiting',updated=?,next_at=?,lease='',until_at=0,
            baseline='',elapsed=0,tools=0,attempts=0,replans=0,reason='',run=run+1 WHERE id=?""",
                (spec["title"], packed(spec), version, now, now, identifier),
            )
        if dest == "queued":
            pins.remember(c, store.scope[0], "job", identifier)
        else:
            pins.forget(c, store.scope[0], "job", identifier)
        text = f"任务 #{identifier} · {spec['title']}\n{describe(spec)}\n"
        text += f"回复「确认任务 {identifier} {version}」后启动。" if dest == "awaiting" else "已预约执行。"
        c.execute(
            "INSERT INTO agent_commands VALUES(?,?,?,?,?,?)", (*store.scope, mid, identifier, text, now)
        )
        return text


def due(store, c, spec, action, job, now):
    if action == "edit":
        raise ValueError("请在巡查中心编辑规则。")
    if action not in ("approve", "resume", "run_now", "retry"):
        return now
    if not authorized(c, store.s, store.db, spec):
        raise ValueError("授权已改变，请编辑并重新确认规则。")
    rule = spec["schedule"]
    if rule["until"] and rule["until"] <= now:
        raise ValueError("任务已过期。")
    if action == "run_now":
        if job["state"] != "queued" or rule["once"]:
            raise ValueError("只能立即运行已确认的周期任务。")
        return now
    if action == "retry":
        return now
    target = timing.next_slot(rule, now)
    if target is None:
        raise ValueError("任务时间已过，请重新设置。")
    return target


def delivery(c, s, db, pkg):
    r = c.execute(
        "SELECT spec FROM agent_jobs WHERE id=? AND bot=? AND owner=? AND version=? AND kind='patrol' AND state IN ('queued','running','done','failed')",
        (pkg["source"], s.bot_qq, s.owner_qq, pkg["version"]),
    ).fetchone()
    if not r:
        return False
    spec = json.loads(r[0])
    until = spec["schedule"].get("until")
    return bool((not until or until > time.time()) and authorized(c, s, db, spec))


def simulation_job(c, s, db, args):
    """Simulation must use exactly the approved, currently queued rule and checkpoint."""
    if not state(c, "features", "patrol_simulation", True):
        raise ValueError("规则预演已关闭。")
    if type(args.get("version")) is not int or not isinstance(args.get("id"), str):
        raise ValueError("请提供任务和版本。")
    row = c.execute(
        "SELECT * FROM agent_jobs WHERE id=? AND bot=? AND owner=? AND kind='patrol' AND state='queued' AND version=?",
        (args["id"], s.bot_qq, s.owner_qq, args["version"]),
    ).fetchone()
    if not row or row["run"] != args.get("run", row["run"]):
        raise ValueError("任务已变更，请刷新。")
    spec = json.loads(row["spec"])
    until = spec["schedule"]["until"]
    if (until and until <= time.time()) or not authorized(c, s, db, spec) or spec != args.get("spec", spec):
        raise ValueError("巡查已到期或授权已改变。")
    return dict(row)


def purge_pending(s, db):
    """Discard temporary content on expiry, account revocation or policy revision."""
    with closing(db.connect()) as c:
        jobs = c.execute(
            """SELECT DISTINCT j.id,j.spec,j.version FROM patrol_pending_events p
                JOIN agent_jobs j ON j.id=p.job WHERE j.bot=? AND j.owner=?""",
            (s.bot_qq, s.owner_qq),
        ).fetchall()
        revoked = [(r["id"], r["version"]) for r in jobs if not authorized(c, s, db, json.loads(r["spec"]))]
        if (
            not revoked
            and not c.execute(
                "SELECT 1 FROM patrol_pending_events WHERE expires<=? LIMIT 1", (time.time(),)
            ).fetchone()
        ):
            return
    with db.transaction() as c:
        c.execute("DELETE FROM patrol_pending_events WHERE expires<=?", (time.time(),))
        c.executemany("DELETE FROM patrol_pending_events WHERE job=? AND version=?", revoked)
