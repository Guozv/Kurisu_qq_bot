"""Read-only projections for the navigation shell. Never open a vendor or model session."""

from contextlib import closing
import re
import time

from fastapi import Depends, HTTPException

from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import configured, private_scope


def _jobs(c, scope, query="", limit=5):
    rows = c.execute(
        """SELECT id,title,kind,state,updated FROM agent_jobs
           WHERE bot=? AND owner=? AND (instr(lower(id),lower(?)) OR instr(lower(title),lower(?)))
           ORDER BY updated DESC,id LIMIT ?""",
        (*scope, query, query, limit),
    )
    return [dict(row) for row in rows]


def install(app, s, db, authenticated):
    scope = s.bot_qq, s.owner_qq

    def owner(c):
        return configured(s) and scope == (s.bot_qq, s.owner_qq) and route(c, s)

    @app.get("/api/workspace/home", dependencies=[Depends(authenticated)])
    def home():
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            if scope != (s.bot_qq, s.owner_qq):
                raise HTTPException(403, "管理账号已变更，请重新登录。")
            policy = state(c, "ai_egress", "policy", {})
            health = state(c, "ai_egress", "health", {})
            network = "unknown"
            if policy:
                if policy.get("paused"):
                    network = "paused"
                elif health.get("at", 0) > time.time() - 600:
                    network = "healthy" if health.get("ok") and policy.get("verified") else "failed"
                else:
                    network = "stale"
            aux = state(c, "hybrid", f"{scope[0]}:runtime", {})
            local = "off"
            if aux.get("available") and aux.get("configured"):
                if aux.get("blocked"):
                    local = "failed"
                elif aux.get("recovering") or aux.get("paused_until", 0) > time.time():
                    local = "paused"
                elif aux.get("last_success") and aux["last_success"] > aux.get("last_error_at", 0):
                    local = "recent"
                else:
                    local = "configured"
            view = dict(network=network, local=local, now=time.time(), jobs=[], counts={}, owner=False)
            view["restarts"] = [
                name for name, in c.execute(
                    """SELECT key FROM state WHERE namespace='supervision'
                       AND json_extract(value,'$.at')>? ORDER BY json_extract(value,'$.at') DESC LIMIT 5""",
                    (view["now"] - 3600,),
                ) if re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", name)
            ]
            view["background_errors"] = [
                name for name, in c.execute(
                    """SELECT key FROM state WHERE namespace='health' AND key LIKE 'plugin:%'
                       AND json_extract(value,'$.status')='error' AND json_extract(value,'$.at')>? LIMIT 5""",
                    (view["now"] - 3600,),
                ) if re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", name)
            ]
            if not owner(c):
                return view
            view["owner"] = True
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "agent_jobs" in tables:
                view["jobs"] = _jobs(c, scope)
                view["counts"] = dict(
                    c.execute(
                        "SELECT state,count(*) FROM agent_jobs WHERE bot=? AND owner=? GROUP BY state", scope
                    )
                )
            if "personal_packages" in tables:
                view["issues"] = c.execute(
                    """SELECT count(*) FROM outbox o JOIN personal_packages p ON o.body=p.token
                       WHERE p.bot=? AND p.owner=? AND o.target_kind='private' AND o.target_id=p.owner
                       AND o.dedupe_key LIKE 'personal:%' AND o.status IN ('failed','uncertain')
                       AND p.expires>? AND o.created_at>?""",
                    (*scope, view["now"], view["now"] - 7 * 86400),
                ).fetchone()[0]
            grants = state(c, "site_reader_accounts", private_scope(s), {})
            view["expired"] = sum(r.get("status") == "expired" for r in grants.values())
            return view

    @app.post("/api/workspace/find-tasks", dependencies=[Depends(authenticated)])
    def find_tasks(body: dict):
        q = body.get("query")
        if (
            set(body) != {"query"}
            or not isinstance(q, str)
            or not re.fullmatch(r"[^\x00-\x1f]{1,80}", q.strip())
        ):
            raise HTTPException(422, "请输入任务名称或编号。")
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            if not owner(c):
                return {"items": []}
            return {"items": _jobs(c, scope, q.strip().removeprefix("#"), 12)}
