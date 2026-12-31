"""Private work progress. Controls affect only a versioned outline, never an external job."""

from contextlib import closing
from types import SimpleNamespace

from fastapi import HTTPException
from packages.agent import experience, graph, work
from packages.core.personal_delivery import put, route
from packages.core.profile_memory import ProfileError


def _bound(c, app, row):
    grant = row["grant"]
    return grant and grant == work._stamp(c, app, grant[0])


def _project(c, app, row):
    proof = row.get("proofs", {})
    valid = set()
    for ref in row["files"]:
        try:
            d = app.memory.library._get(c, ref["id"], ref["version"])
        except ProfileError:
            continue
        if d["project"] in (0, row["grant"][0]):
            valid.add((d["id"], d["version"]))
    invalid = graph.descendants(
        row, {int(i) for i, p in proof.items() if p.get("file") and tuple(p["file"]) not in valid}
    )
    complete = set(row["verified"]) - invalid
    edges = {e["step"]: e["after"] for e in row.get("edges", [])}
    ready = graph.ready(row, complete)
    steps = []
    for i, title in enumerate(row["checks"], 1):
        state = (
            "expired"
            if i in invalid
            else "checked"
            if i in complete
            else "ready"
            if i in ready
            else "blocked"
        )
        source = proof.get(str(i), {})
        steps.append(
            dict(
                step=i,
                label=title,
                state=state,
                after=edges.get(i, []),
                tool=source.get("tool"),
                checked_at=source.get("checked_at"),
                archived=bool(source.get("archived")),
                fresh=i in row.get("fresh", []),
            )
        )
    return dict(
        id=row["id"],
        version=row["version"],
        project=row["grant"][0],
        updated=row["at"],
        title=row["title"],
        paused=bool(row.get("paused")),
        steps=steps,
        verified=len(complete),
        files=len(valid),
        missing_files=len(row["files"]) - len(valid),
        stats=row.get("stats", {}),
        traces=row.get("traces", []),
        failures=row.get("failures", {}),
    )


def install(server, settings, db, store, memory, auth, base):
    app = SimpleNamespace(db=db, settings=settings, store=store, memory=memory)
    path = base + "/work"

    @server.get(path, dependencies=auth)
    def listing():
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            rows = [_project(c, app, row) for row in reversed(work._rows(c, app)) if _bound(c, app, row)]
            tips = [
                dict(
                    project=r["grant"][0],
                    **{k: r[k] for k in ("tool", "alternative", "code", "successes", "failures", "at")},
                )
                for r in experience.rows(c, memory.scope, store.clock())
                if _bound(c, app, r)
            ]
        return dict(items=rows, methods=tips, ttl=work.TTL, limit=work.CAP)

    @server.post(path, dependencies=auth)
    def change(body: dict):
        action = body.get("action")
        if not isinstance(action, str) or action not in {
            "pause",
            "resume",
            "remove",
            "redo",
            "attach",
            "forget_method",
        }:
            raise HTTPException(422, "请选择有效操作。")
        if body.get("confirmed") is not True:
            raise HTTPException(422, "请核对后确认。")
        with db.transaction() as c:
            if not route(c, settings):
                raise HTTPException(403, "主人账号已变更。")
            if action == "forget_method":
                methods = experience.rows(c, memory.scope, store.clock())
                kept = [
                    r
                    for r in methods
                    if not (
                        _bound(c, app, r)
                        and r["grant"][0] == body.get("project")
                        and all(r[k] == body.get(k) for k in ("tool", "code", "alternative", "at"))
                    )
                ]
                if len(kept) == len(methods):
                    raise HTTPException(409, "经验已变化，请刷新。")
                put(c, experience.NS, memory.scope, kept)
                return {"receipt": "已移除这条方法经验。"}
            rows = work._rows(c, app)
            row = next((r for r in rows if r["id"] == body.get("id") and _bound(c, app, r)), None)
            if not row or type(body.get("version")) is not int or body["version"] != row["version"]:
                raise HTTPException(409, "进度已更新或授权已变化，请刷新。")
            if action == "remove":
                rows.remove(row)
            elif action == "redo":
                step = body.get("step")
                if type(step) is not int or not 1 <= step <= len(row["checks"]):
                    raise HTTPException(422, "步骤编号无效。")
                dirty = graph.descendants(row, {step})
                row["verified"] = [i for i in row["verified"] if i not in dirty]
                row["fresh"] = [i for i in row.get("fresh", []) if i not in dirty]
                row["proofs"] = {i: p for i, p in row.get("proofs", {}).items() if int(i) not in dirty}
            elif action == "attach":
                if type(body.get("file")) is not int or type(body.get("file_version")) is not int:
                    raise HTTPException(422, "请选定一个有效的文件版本。")
                try:
                    doc = memory.library._get(c, body["file"], body["file_version"])
                except ProfileError:
                    raise HTTPException(409, "文件已过期或变更。") from None
                if doc["project"] != row["grant"][0] or doc["status"] != "ready":
                    raise HTTPException(409, "只能补充同项目、解析完成的原件。")
                if len(row["files"]) >= 8 or any(d["id"] == doc["id"] for d in row["files"]):
                    raise HTTPException(409, "文件已绑定或已达八份上限。")
                row["files"].append(dict(id=doc["id"], version=doc["version"]))
            else:
                row["paused"] = action == "pause"
            row["version"] += 1
            put(c, work.NS, memory.scope, rows)
        return {
            "receipt": dict(
                pause="已暂停此进度的接续。",
                resume="已恢复，私聊说继续即可接续。",
                remove="已清除此进度，原文件和周期任务保持不变。",
                attach="已关联文件。下次继续时重新核验。",
                redo="已标记本项及下游步骤待重查。下次继续时生效。",
            )[action]
        }
