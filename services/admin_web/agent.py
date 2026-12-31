"""Private dashboard; all writes are owner-scoped and use authenticated POST."""

import json
import re
import time
from contextlib import closing
from datetime import datetime
from fastapi import Depends, HTTPException, Request
from .console import require_module
from packages.core.agent_metrics import MAX_REQUESTS, Metrics, ZONE, run_limit
from packages.core.agent_store import JobStore, LABELS, describe, reason_text
from packages.core import agent_mode, patrol, ai_egress, execution_audit, file_continuation, private_reliability
from packages.core.profile_memory import ProfileError
from packages.core.private_hybrid import configured, private_scope, batch_stats
from packages.core.private_memory import PrivateMemory
from packages.core.personal_delivery import delivery_token, put, route


# Keep connection diagnostics separate from stopped jobs that need different inputs.
_REASONS = (
    "connect",
    "rate_limit",
    "auth",
    "quota",
    "certificate",
    "uncertain",
    "interrupted",
    "gpt_offline",
)
_RECOVERY = (
    " AND kind='workflow' AND state IN ('paused','queued') AND reason IN ("
    + ",".join("?" for _ in _REASONS)
    + ")"
)


_NETWORK_ACTIONS = ("test", "restart", "pause", "resume")


def _network_info(info):
    # Explicit public surface. Future route/config fields must stay server-side.
    return {
        key: info[key]
        for key in (
            "mode",
            "verified",
            "paused",
            "healthy",
            "updated_at",
            "tcp_ms",
            "tls_ms",
            "first_ms",
            "requests",
            "successes",
            "reused",
            "pending",
            "last_error",
        )
    }


def install(app, settings, db, authenticated):
    if not configured(settings):
        return
    store = JobStore(settings, db)
    memory = PrivateMemory(settings, db)
    metrics = Metrics(settings, db)
    db.execute_script(execution_audit.SCHEMA)
    bot, owner = store.scope
    base = "/api/workspace/agent"

    def require():
        with closing(db.connect()) as c:
            if not route(c, settings) or (settings.bot_qq, settings.owner_qq) != store.scope:
                raise HTTPException(403, "私人助手尚未启动或主人账号已变更。")

    auth = [Depends(authenticated), Depends(require)]
    from .patrol import install as install_patrol
    install_patrol(app,settings,db,store,auth,base)
    from .goals import install_goals
    install_goals(app,settings,db,store,auth,base)
    from .tasks import install_tasks
    install_tasks(app,settings,db,store,auth,base)
    from .work import install as install_work
    install_work(app,settings,db,store,memory,auth,base)

    @app.get(base + "/stability", dependencies=auth)
    def stability(hours: int = 24):
        from packages.core.stability import dashboard
        if hours not in (24, 168):
            raise HTTPException(422, "统计范围仅支持 24 小时或 7 天。")
        return dashboard(settings, db, hours)

    @app.get(base + "/network", dependencies=auth)
    def network():
        return _network_info(ai_egress.status(db))

    @app.post(base + "/network", dependencies=auth)
    def control_network(body: dict):
        if set(body) != {"action"} or body["action"] not in _NETWORK_ACTIONS:
            raise HTTPException(422, "请选择页面提供的线路操作。")
        current = ai_egress.status(db)
        if current["mode"] != "dedicated" or not current["verified"]:
            raise HTTPException(409, "专用线路尚未启用或未完成来源核对。")
        try:
            return _network_info(ai_egress.command(db, body["action"]))
        except ValueError:
            raise HTTPException(409, "线路状态已变化或仍有操作待处理，请刷新。") from None

    @app.get(base + "/reliability", dependencies=auth)
    def reliability():
        dedicated = ai_egress.status(db)["mode"] == "dedicated"
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            cfg = private_reliability.policy(c, settings)
            configured_proxy = private_reliability.proxy(settings, {"connection": True, "backup": True})
            pending = file_continuation.status(c, settings)
            recovering = c.execute(
                "SELECT count(*) FROM agent_jobs WHERE bot=? AND owner=?" + _RECOVERY,
                (*store.scope, *_REASONS),
            ).fetchone()[0]
            # No proxy URLs, raw prompts, file contents or grant objects leave this endpoint.
            return dict(
                settings={key: cfg[key] for key in (*private_reliability.DEFAULTS, "revision")},
                dedicated=dedicated,
                proxy_configured=not dedicated and bool(configured_proxy),
                recovering=recovering,
                continuation={
                    k: pending[k]
                    for k in ("state", "expected", "until", "job", "candidates", "token")
                    if k in pending
                },
            )

    @app.post(base + "/reliability", dependencies=auth)
    def change_reliability(body: dict):
        if set(body) != {"key", "value", "revision"}:
            raise HTTPException(422, "请一次修改一项设置。")
        if body["key"] == "backup" and body["value"] is True and ai_egress.status(db)["mode"] == "dedicated":
            raise HTTPException(409, "专用线路启用期间不允许使用备用出口。")
        try:
            with db.transaction() as c:
                if not route(c, settings):
                    raise HTTPException(403, "主人账号已变更。")
                private_reliability.change(c, settings, body["key"], body["value"], body["revision"])
            return {"ok": True}
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None

    @app.post(base + "/continuation", dependencies=auth)
    def choose_document(body: dict):
        token = body.get("token")
        choose = body.get("action") == "choose"
        if (
            not isinstance(token, str)
            or not re.fullmatch("[0-9a-f]{24}", token)
            or (
                choose
                and (
                    set(body) != {"action", "token", "id"}
                    or type(body["id"]) is not int
                    or not 0 < body["id"] < 2**63
                )
            )
            or (not choose and (set(body) != {"action", "token"} or body["action"] != "dismiss"))
        ):
            raise HTTPException(422, "请从当前候选资料中选择。")
        try:
            with db.transaction() as c:
                if not route(c, settings):
                    raise HTTPException(403, "主人账号已变更。")
                if choose:
                    file_continuation.choose(c, settings, token, body["id"])
                else:
                    file_continuation.dismiss(c, settings, token)
            return {"ok": True}
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None

    def public(job):
        job = dict(job)
        spec = json.loads(job["spec"])
        job["schedule"] = describe(spec)
        job["label"] = LABELS[job["state"]]
        job["error"] = reason_text(job["reason"]) if job["reason"] else ""
        job["work"] = job["elapsed"] + (
            max(0, time.time() - job["started"]) if job["state"] == "running" else 0
        )
        job["recovery"] = (
            job["reason"]
            if (
                job["kind"] == "workflow"
                and job["state"] in ("paused", "queued")
                and job["reason"] in _REASONS
            )
            else ""
        )
        return {
            k: job[k]
            for k in (
                "id",
                "title",
                "kind",
                "project_id",
                "schedule",
                "version",
                "label",
                "state",
                "created",
                "updated",
                "next_at",
                "run",
                "work",
                "tools",
                "attempts",
                "error",
                "recovery",
            )
        }

    @app.get(base + "/overview", dependencies=auth)
    def overview(offset: int = 0, view: str = "home"):
        if not 0 <= offset <= 100000:
            raise HTTPException(422, "页码无效。")
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            counts = {
                k: n
                for k, n in c.execute(
                    "SELECT state,count(*) FROM agent_jobs WHERE bot=? AND owner=? AND kind!='goal' GROUP BY state",
                    store.scope,
                )
            }
            today = datetime.now(ZONE).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            tasks = (
                c.execute(
                    "SELECT count(*) FROM ddl_reminders WHERE owner_id=? AND status='active' AND due_at<?",
                    (owner, today + 86400),
                ).fetchone()[0]
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='ddl_reminders'").fetchone()
                else 0
            )
            projects = [
                dict(r)
                for r in c.execute(
                    "SELECT id,name FROM private_projects WHERE scope=? AND status='active' ORDER BY name",
                    (memory.scope,),
                )
            ]
            drafts = c.execute(
                "SELECT count(*) FROM personal_mail_drafts d JOIN personal_mail m ON d.mail=m.id WHERE m.bot=? AND m.owner=? AND d.status='pending'",
                store.scope,
            ).fetchone()[0]
            where = {
                "monitor": " AND kind IN ('schedule','github','watch')",
                "pending": " AND state='awaiting'",
                "recovery": _RECOVERY,
            }.get(view, "")
            jobs = [
                public(row)
                for row in c.execute(
                    "SELECT * FROM agent_jobs WHERE bot=? AND owner=? AND kind!='goal'"
                    + where
                    + " ORDER BY updated DESC,id LIMIT 21 OFFSET ?",
                    (*store.scope, *(_REASONS if view == "recovery" else ()), offset),
                )
            ]
            reports = [
                dict(r)
                for r in c.execute(
                    "SELECT id,title,created,job,project_id FROM agent_reports WHERE bot=? AND owner=? ORDER BY created DESC LIMIT 21 OFFSET ?",
                    (*store.scope, offset),
                )
            ]
            require()
            return dict(
                counts=counts,
                projects=projects,
                drafts=drafts,
                tasks=tasks,
                items=jobs[:20],
                exports=execution_audit.files(c, settings, memory.library)
                if view == "jobs" and offset == 0
                else [],
                more=len(jobs) > 20,
                reports=reports[:20],
                more_reports=len(reports) > 20,
                enabled=db.get_state("features", "personal_agent", True),
            )

    @app.post(base + "/jobs", dependencies=auth)
    def create(body: dict):
        values = body.get("spec")
        pid = body.get("project", 0)
        nonce = body.get("request_id")
        if not db.get_state("features", "personal_agent", True):
            raise HTTPException(409, "个人任务已暂停。")
        if (
            type(pid) is not int
            or not 0 <= pid < 2**63
            or not isinstance(nonce, str)
            or not re.fullmatch(r"[\da-zA-Z_-]{12,64}", nonce)
        ):
            raise HTTPException(422, "请求标识或项目无效。")
        if pid:
            with closing(db.connect()) as c:
                if not c.execute(
                    "SELECT 1 FROM private_projects WHERE scope=? AND id=? AND status='active'",
                    (memory.scope, pid),
                ).fetchone():
                    raise HTTPException(409, "请重新选择项目。")
        try:
            return {"receipt": store.create(values, mid="web:" + nonce, epoch=memory.epoch(), project=pid)}
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @app.get(base + "/jobs/{task}", dependencies=auth)
    def detail(task: str):
        with closing(db.connect()) as c:
            try:
                row = store._job(c, task)
            except ValueError:
                raise HTTPException(404, "任务不存在。") from None
            steps = [
                dict(r)
                for r in c.execute(
                    "SELECT step,at,run FROM agent_steps WHERE job=? ORDER BY at DESC LIMIT 30", (task,)
                )
            ]
            usage = c.execute(
                "SELECT requests FROM agent_run_usage WHERE bot=? AND owner=? AND job=? AND run IN (?,?) ORDER BY run DESC LIMIT 1",
                (*store.scope, task, row["run"], row["run"] - 1),
            ).fetchone()
            branches = [
                dict(r)
                for r in c.execute(
                    """SELECT step,state,run,updated FROM agent_branches
                          WHERE job=? AND version=? AND run IN (?,?) ORDER BY updated DESC LIMIT 30""",
                    (task, row["version"], row["run"], row["run"] - 1),
                )
            ]
            for b in branches:
                if b["state"] == "running" and (row["state"] != "running" or b["run"] != row["run"]):
                    b["state"] = "stopped"
            extra = {}
            if row["kind"] == "workflow":
                from packages.core.workflow_state import detail as workflow_detail

                extra["workflow"] = workflow_detail(c, settings, row)
            return dict(
                public(row),
                **extra,
                requests=usage[0] if usage else 0,
                branches=branches,
                steps=steps,
                definition=patrol.visible(json.loads(row["spec"])) if row["kind"]=="patrol" else json.loads(row["spec"]),
            )

    @app.post(base + "/jobs/{task}", dependencies=auth)
    def control(task: str, body: dict):
        if not isinstance(body.get("action"), str):
            raise HTTPException(422, "请指定操作。")
        try:
            if body["action"] in ("resume", "retry"):
                with closing(db.connect()) as c:
                    job = store._job(c, task)
                    if (
                        job["kind"] == "workflow"
                        and c.execute(
                            """SELECT 1 FROM personal_packages p JOIN outbox o ON o.body=p.token
                           WHERE p.bot=? AND p.owner=? AND p.source=? AND p.kind='workflow'
                           AND o.status IN ('sending','uncertain','sent','pending') LIMIT 1""",
                            (*store.scope, task),
                        ).fetchone()
                    ):
                        raise HTTPException(409, "最终结果已有投递记录，请在 QQ 核对。")
                    if (
                        job["kind"] == "workflow"
                        and job["reason"] in ("uncertain", "interrupted")
                        and body.get("confirmed_unknown") is not True
                    ):
                        raise HTTPException(409, "GPT 请求结果未知，请先核对并确认继续。")
            return {
                "receipt": store.control(
                    task, body["action"], body.get("version"), changes=body.get("changes"),
                    confirmed_unknown=body.get("confirmed_unknown") is True,
                )
            }
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    def report(c, rid):
        row = c.execute(
            "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND id=?", (*store.scope, rid)
        ).fetchone()
        if not row:
            raise HTTPException(404, "报告不存在。")
        return dict(row)

    @app.get(base + "/reports/{rid}", dependencies=auth)
    def get_report(rid: str):
        with closing(db.connect()) as c:
            row = report(c, rid)
            return {
                **{k: row[k] for k in ("id", "title", "created", "summary", "body", "project_id")},
                "sources": json.loads(row["sources"]),
            }

    @app.post(base + "/reports/{rid}/delete", dependencies=auth)
    def delete_report(rid: str, body: dict):
        if body.get("confirm") is not True:
            raise HTTPException(422, "请确认删除。")
        with closing(db.connect()) as c:
            row = report(c, rid)
        memory.forget_source(row["source_key"])
        token = delivery_token(settings, row["source_key"])
        with db.transaction() as c:
            report(c, rid)
            c.execute("DELETE FROM agent_reports WHERE id=?", (rid,))
            c.execute("DELETE FROM agent_steps WHERE job=? AND run=?", (row["job"], row["run"]))
            c.execute(
                "UPDATE outbox SET status='cancelled' WHERE target_id=? AND status='pending' AND body=?",
                (owner, token),
            )
            c.execute("DELETE FROM personal_packages WHERE token=?", (token,))
        return {"ok": True}

    @app.post(base + "/exports/{artifact}/retry", dependencies=auth)
    def resend(artifact: str, body: dict):
        # Only the owner can explicitly resolve an uncertain delivery as missing.
        from packages.core import personal_delivery

        if (
            set(body) != {"confirmed_missing", "attempts"}
            or body["confirmed_missing"] is not True
            or type(body["attempts"]) is not int
        ):
            raise HTTPException(422, "请先在 QQ 核对是否已收到。")
        with db.transaction() as c:
            row = c.execute(
                """SELECT o.* FROM outbox o JOIN owner_pdf_exports e ON o.dedupe_key='personal:'||e.token||':artifact'
                 JOIN owner_artifacts a ON a.id=e.artifact
                 WHERE a.scope=? AND e.artifact=? AND o.status IN ('uncertain','failed') AND o.attempts=?""",
                (memory.scope, artifact, body["attempts"]),
            ).fetchone()
            if not row or not personal_delivery.lookup(c, settings, row):
                raise HTTPException(409, "原件、权限或投递记录已变化，请刷新。")
            c.execute(
                "UPDATE outbox SET status='pending',next_attempt=?,last_error=NULL WHERE id=?",
                (time.time(), row["id"]),
            )
        return {"ok": True}

    @app.post(base + "/feedback", dependencies=auth)
    def vote(body: dict):
        if (
            set(body) != {"ref", "kind", "choice"}
            or any(not isinstance(v, str) for v in body.values())
            or body["kind"] not in {"pdf", "workflow"}
            or body["choice"] not in execution_audit.VOTES | {"undo"}
        ):
            raise HTTPException(422, "无效的反馈。")
        ref = body["ref"]
        with db.transaction() as c:
            from packages.core.agent_quality import _enabled

            if not _enabled(c, settings) or not route(c, settings):
                raise HTTPException(403, "反馈记录已暂停。")
            if body["kind"] == "pdf":
                allowed = any(
                    item["id"] == ref for item in execution_audit.files(c, settings, memory.library)
                )
            else:
                allowed = c.execute(
                    "SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND kind='workflow'",
                    (*store.scope, ref),
                ).fetchone()
            if not allowed:
                raise HTTPException(404, "未找到此任务。")
            scope = private_scope(settings)
            key = (scope, body["kind"], ref)
            c.execute("DELETE FROM agent_task_votes WHERE scope=? AND kind=? AND ref=?", key)
            if body["choice"] != "undo":
                c.execute(
                    "INSERT INTO agent_task_votes VALUES(?,?,?,?,?)", (*key, body["choice"], time.time())
                )
        return {"ok": True}

    @app.get(base + "/metrics", dependencies=auth)
    def statistics(days: int = 7):
        if days not in (1, 7, 30):
            raise HTTPException(422, "时间范围无效。")
        data = metrics.summary(days)
        data["team"] = {"enabled": True, **db.get_state("agent_team", metrics.key, {})}
        data["team"]["limit"] = run_limit({}, data["team"])
        data["limits"]["per_run"] = run_limit(data["limits"])
        data["runtime"] = db.get_state("agent_performance", metrics.key, {})
        with closing(db.connect()) as c:
            data["autonomous"] = agent_mode.autonomous_policy(c, settings)
            data["execution"] = execution_audit.summary(c, settings, days)
            data["batches"] = batch_stats(db, settings, days)
            data["tasks"] = {
                k: n
                for k, n in c.execute(
                    "SELECT state,count(*) FROM agent_jobs WHERE bot=? AND owner=? AND updated>=? GROUP BY state",
                    (*store.scope, time.time() - days * 86400),
                )
            }
        return data

    @app.post(base + "/autonomous", dependencies=auth)
    def change_autonomous(body: dict):
        if (
            set(body) != {"enabled", "revision"}
            or type(body["enabled"]) is not bool
            or type(body["revision"]) is not int
        ):
            raise HTTPException(422, "请使用当前页面的自主模式开关。")
        with db.transaction() as c:
            if not route(c, settings) or (settings.bot_qq, settings.owner_qq) != store.scope:
                raise HTTPException(403, "主人账号已变更。")
            policy = agent_mode.autonomous_policy(c, settings)
            if policy["revision"] != body["revision"]:
                raise HTTPException(409, "设置已变化，请刷新。")
            policy.update(enabled=body["enabled"], revision=policy["revision"] + 1)
            put(c, agent_mode.AUTONOMOUS_NS, private_scope(settings), policy)
        return policy

    @app.post(base + "/team", dependencies=auth)
    def team(body: dict):
        if (
            set(body) != {"enabled", "limit"}
            or type(body["enabled"]) is not bool
            or type(body["limit"]) is not int
            or not 1 <= body["limit"] <= MAX_REQUESTS
        ):
            raise HTTPException(422, f"每轮复杂研究允许 1 至 {MAX_REQUESTS} 次 GPT 请求。")
        db.set_state("agent_team", metrics.key, body)
        return {"ok": True}

    @app.post(base + "/config", dependencies=auth)
    def configure(body: dict, request: Request):
        require_module(request, "agent" if set(body) == {"enabled"} else "system")
        if set(body) == {"enabled"} and type(body["enabled"]) is bool:
            db.set_state("features", "personal_agent", body["enabled"])
        elif (
            set(body) in ({"warn", "limit"}, {"warn", "limit", "per_run"})
            and all(type(n) is int and 0 <= n <= 100000 for n in body.values())
            and body["warn"] > 0
            and 1 <= body.get("per_run", MAX_REQUESTS) <= MAX_REQUESTS
        ):
            with db.transaction() as c:
                row = c.execute(
                    "SELECT value FROM state WHERE namespace='agent_limits' AND key=?", (metrics.key,)
                ).fetchone()
                limits = {**(json.loads(row[0]) if row else {}), **body}
                if limits.get("per_run") == MAX_REQUESTS:
                    limits.pop("per_run", None)
                c.execute(
                    "INSERT OR REPLACE INTO state VALUES('agent_limits',?,?)",
                    (metrics.key, json.dumps(limits)),
                )
        else:
            raise HTTPException(422, "阈值需为正整数，每日上限可设为 0，每轮上限为 1 至 12 次。")
        return {"ok": True}
