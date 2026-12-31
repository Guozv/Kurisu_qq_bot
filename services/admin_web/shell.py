"""Read-only projections for the navigation shell. Never open a vendor or model session."""

from contextlib import closing
import os
import re
import sqlite3
import time

from fastapi import Depends, HTTPException

from packages.platform.read_view import ProjectionPending
from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import configured, private_scope


def _jobs(c, scope, query="", limit=5):
    goals = c.execute("SELECT 1 FROM sqlite_master WHERE name='agent_goals'").fetchone()
    # The placeholder job has neither a user-facing title nor a task state.
    source = "SELECT id,title,kind,state,updated FROM agent_jobs WHERE bot=? AND owner=? AND kind!='goal'"
    args = list(scope)
    if goals:
        source += """ UNION ALL SELECT id,coalesce(json_extract(spec,'$.objective'),'长期目标'),
            'goal',state,updated FROM agent_goals WHERE bot=? AND owner=? AND json_valid(spec)"""
        args.extend(scope)
    rows = c.execute(
        f"""SELECT * FROM ({source}) WHERE instr(lower(id),lower(?)) OR instr(lower(title),lower(?))
            ORDER BY updated DESC,id LIMIT ?""",
        (*args, query, query, limit),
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
            enabled = state(c, "hybrid", str(scope[0]), {}).get("enabled", True)
            if enabled and aux.get("available") and aux.get("configured"):
                now = time.time()
                if aux.get("blocked"):
                    local = "failed"
                elif (aux.get("recovering") or aux.get("paused_until", 0) > now or
                      any(until > now for until in (aux.get("paused_tasks") or {}).values())):
                    local = "paused"
                elif aux.get("last_error_at", 0) > aux.get("last_success", 0):
                    local = "failed"
                else:
                    local = "recent" if aux.get("last_success") else "configured"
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

    @app.get("/api/console/workbench", dependencies=[Depends(authenticated)])
    def workbench():
        """Counts only. Don't prefetch a mailbox, a material feed or a model session."""
        from packages.core import goal_events, goal_store
        from packages.core.relay_cache import RelayCache, TTL
        from scripts.fetch_embeddings import vector_dir
        from .project_hub import _pending

        view = home()
        view.update(attention={}, relay=None, recent=[], incomplete=[])
        if not view["owner"]:
            return view
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            if not owner(c):
                raise HTTPException(403, "主人授权已变化。")
            now = view["now"]
            try:
                pending = _pending(c, s, private_scope(s), scope, 0)
                view["attention"] = {key: pending[key]["total"] for key in
                                     ("approvals", "drafts", "records", "proposals")}
                decisions = c.execute("SELECT count(*) FROM agent_goals WHERE bot=? AND owner=? "
                                      "AND state='awaiting' AND ends>?", (*scope, now)).fetchone()[0]
                for row in c.execute("SELECT * FROM agent_goals WHERE bot=? AND owner=? AND starts<=? AND ends>?",
                                     (*scope, now, now)):
                    g = goal_store.decode(row)
                    if g["state"] in goal_store.ACTIVE and goal_store.authorized(c, s, g, allow_expired=True):
                        counts = goal_events.counts(c, g, now, goal_store.blocked_events(c, s, g))
                        decisions += counts["conflicts"] + counts["pending"]
                view["attention"]["goals"] = decisions
            except (sqlite3.Error, ValueError, KeyError):
                view["incomplete"].append("agent")
            view["groups"] = len(state(c, "access", "groups", s.group_ids))
            source_ids = list(state(c, "relay", f"{scope[0]}:{scope[1]}", {}).get("sources", {}))
            if (c.execute("SELECT 1 FROM sqlite_master WHERE name='group_memory_vectors'").fetchone()
                    and c.execute("SELECT 1 FROM group_memory_vectors WHERE bot=? LIMIT 1", (scope[0],)).fetchone()):
                # The admin host and the bot may have different filesystems.
                # Only a fresh bot heartbeat can attest to a warmed encoder.
                beat = state(c, "health", "qqbot", {})
                beat = beat if isinstance(beat, dict) else {}
                stamp = beat.get("at")
                ready = beat.get("vector_ready")
                fresh = isinstance(stamp, (float, int)) and 0 <= now - stamp < 60
                view["vector_ready"] = ready if fresh and type(ready) is bool and beat.get("status") == "running" else None
                folder = vector_dir() if os.environ.get("KURISU_VECTOR_DIR") else s.data_dir / "models" / vector_dir().name
                view["vector_files"] = all((folder / f).is_file() for f in ("model_int8.onnx", "tokenizer.json"))
            view["recent"] = [dict(r) for r in c.execute(
                "SELECT action, state, created_at FROM admin_jobs WHERE bot=? AND owner=? "
                "ORDER BY created_at DESC LIMIT 5", scope
            )]
            c.rollback()
            if not owner(c):
                raise HTTPException(403, "主人授权已变化。")
        cache = RelayCache(s)
        if source_ids and cache.path.exists():
            try:
                with cache._projection() as rc:
                    from packages.core.profile_memory import packed
                    # The delivery stage can update a candidate without touching
                    # its evaluation job. Count each active candidate only once.
                    fields = (cache.owner, packed(source_ids), now - TTL)
                    counts = dict(rc.execute(
                        "SELECT c.status,count(*) FROM relay_candidates c JOIN items i ON i.id=c.item_id "
                        "WHERE c.owner=? AND c.gid IN (SELECT value FROM json_each(?)) "
                        "AND c.gid=i.gid AND i.at>? AND i.excluded=0 AND i.archived=0 "
                        "AND c.status IN ('waiting_manual','delivery_failed','delivery_uncertain','partial_sent') "
                        "GROUP BY c.status", fields,
                    ))
                    counts["model_unavailable"] = rc.execute(
                        "SELECT count(*) FROM relay_evaluation_jobs j JOIN items i ON i.id=j.item_id "
                        "WHERE j.owner=? AND j.gid IN (SELECT value FROM json_each(?)) "
                        "AND j.gid=i.gid AND i.at>? AND i.excluded=0 AND i.archived=0 "
                        "AND j.status='model_unavailable' AND j.paused=0", fields,
                    ).fetchone()[0]
                view["relay"] = counts
            except (sqlite3.Error, OSError, ProjectionPending):
                view["incomplete"].append("relay")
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
