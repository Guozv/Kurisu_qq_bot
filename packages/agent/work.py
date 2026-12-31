"""Owner work index. Only accepted turns may persist a bounded, data-free outline."""

from __future__ import annotations

from contextlib import closing
import json
import re
import secrets

from packages.core import agent_mode, agent_source_files
from packages.core.agent_registry import Tool, error
from packages.core.personal_delivery import put, state
from packages.core.private_hybrid import clean, owner
from packages.core.profile_memory import ProfileError
from . import graph, experience

NS = "agent_work_index"
TTL = 7 * 86400
CAP = 32
INTERNAL = {
    "revise_work",
    "plan_work",
    "list_work",
    "resume_work",
    "verify_work",
    "discover_tools",
    "request_deep_reasoning",
    "read_private_context",
}


def _rows(c, app):
    now = app.store.clock()
    return [row for row in state(c, NS, app.memory.scope, []) if 0 <= now - row["at"] < TTL]


def purge(c, app):
    methods = state(c, experience.NS, app.memory.scope, [])
    if methods and (active := experience.rows(c, app.memory.scope, app.store.clock())) != methods:
        put(c, experience.NS, app.memory.scope, active)
    rows = state(c, NS, app.memory.scope, [])
    if rows and (fresh := _rows(c, app)) != rows:
        put(c, NS, app.memory.scope, fresh)


def _stamp(c, app, project):
    cfg = app.memory._options(c)
    auto = agent_mode.autonomous_policy(c, app.settings)
    mode = agent_mode.current(c, app.settings)
    if not (cfg["memory"] and auto["enabled"] and mode["enabled"]) or project is None:
        return None
    if (
        project
        and not c.execute(
            "SELECT 1 FROM private_projects WHERE scope=? AND id=? AND status='active'",
            (app.memory.scope, project),
        ).fetchone()
    ):
        return None
    return [project, cfg["revision"], cfg["invalid_before"], auto["revision"], mode["revision"]]


def _project(turn):
    return turn.app.memory.project_id(turn.req)


def _visible(turn):
    app = turn.app
    project = _project(turn)
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        stamp = _stamp(c, app, project)
        return [r for r in reversed(_rows(c, app)) if stamp and r["grant"] == stamp and not r.get("paused")]


def _label(turn, value):
    # Do not persist model-written summaries, tool outputs or arbitrary history.
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 80 or value not in turn.req.text:
        return ""
    if re.search(r"@|://|验证码|密码|口令|令牌|密钥|\d{6,}|\[CQ:", value, re.I):
        return ""
    return clean(value, turn.app.settings, limit=80)


async def plan(turn, args):
    title = _label(turn, args["title"])
    checks = [_label(turn, label) for label in args["checks"]]
    if not title or not all(checks) or len(set(checks)) != len(checks):
        return error("标题和核对项须为本条主人原文中的不同短语，请勿包含身份编号和私密信息。")
    if turn.work:
        return error("本轮已有任务，请继续现有任务。")
    try:
        edges = graph.validate(len(checks), args.get("dependencies", []))
    except ValueError as exc:
        return error(str(exc))
    project = _project(turn)
    with closing(turn.app.db.connect()) as c:
        grant = _stamp(c, turn.app, project)
    # Avoid passcode-shaped identifiers without exempting any text from privacy screening.
    identifier = secrets.token_hex(6)
    while re.search(r"\d{6}", identifier):
        identifier = secrets.token_hex(6)
    turn.work = dict(
        id=identifier,
        title=title,
        checks=checks,
        edges=edges,
        risk=args.get("review", "auto"),
        grant=grant,
        version=0,
        previous=[],
        files=[],
        verified=[],
    )
    return dict(
        ok=True,
        data=dict(
            **graph.status(turn),
            persistent=bool(grant),
            method_hints=experience.recall(turn),
            available_evidence={k: v[0] for k, v in turn.evidence.items()},
        ),
    )


async def listing(turn, args):
    rows = _visible(turn)
    if rows:
        versions = {(r["id"], r["version"]) for r in rows}
        turn.guard(lambda: versions.issubset({(r["id"], r["version"]) for r in _visible(turn)}))
    return dict(
        ok=True,
        data=[
            dict(
                id=r["id"],
                title=r["title"],
                updated=int(r["at"]),
                version=r["version"],
                checks=r["checks"],
                verified=r["verified"],
            )
            for r in rows
        ],
    )


def _still_current(turn, row):
    return any(r["id"] == row["id"] and r["version"] == row["version"] for r in _visible(turn))


async def _recheck_files(turn, row, docs):
    """Recover limited prior evidence from the same live version, never from saved text."""
    from . import acceptance

    live = {(doc["id"], doc["version"]) for doc in docs}
    if (
        not live
        or turn.req.reply_message_id
        or turn.req.quoted_text
        or getattr(turn.req, "_agent_upload_refs", None)
        or "read_file" not in turn.catalog
    ):
        return []
    tool = turn.catalog["read_file"]
    if not turn.enabled(tool):
        return []
    restored = []
    checked = {}
    for key, proof in row.get("proofs", {}).items():
        i = int(key)
        if (
            tuple(proof.get("file", [])) not in live
            or "position" not in proof
            or i not in graph.ready(turn.work, turn.verified)
            or i in turn.refs.get("invalidated", ())
            or len(restored) >= 4
        ):
            continue
        ident, offset = proof["file"][0], proof["offset"]
        if (ident, offset) not in checked:
            if len(checked) >= 2 or turn.calls >= 31:
                break
            params = dict(id=ident, offset=offset)
            turn.calls += 1
            result = await turn.call(tool, json.dumps(params), turn.calls)
            data = result.get("data", {})
            if not result.get("ok") or result.get("receipt") or data.get("file", {}).get("id") != ident:
                break
            visible = json.loads(acceptance.observe(turn, tool.name, result, params))
            checked[ident, offset] = (visible.get("evidence_ref"), data.get("passages", []))
        ref, parts = checked[ident, offset]
        pos, start, length = proof["position"]
        if not ref or not 0 <= pos < len(parts):
            continue
        quote = parts[pos]["text"][start : start + length]
        if len(quote) != length or not turn.safe(quote):
            continue
        check = await acceptance.verify(turn, dict(matches=[dict(step=i, ref=ref, quote=quote)]))
        if check["ok"]:
            restored.append(dict(step=i, ref=ref, quote=quote))
    return restored


async def resume(turn, args):
    if turn.work:
        return error("本轮已选择任务。")
    rows = [r for r in _visible(turn) if r["id"] == args["id"] and r["version"] == args["version"]]
    if len(rows) != 1:
        return error("任务已过期、跨项目或版本变化，请重新 list_work。")
    row = rows[0]
    app = turn.app
    docs = []
    with closing(app.db.connect()) as c:
        for ref in row["files"]:
            try:
                doc = app.memory.library._get(c, ref["id"], ref["version"])
            except ProfileError:
                continue
            if doc["project"] in (0, row["grant"][0]):
                docs.append(doc)
    if row["files"] or "read_file" in row["previous"]:
        live = [d["id"] for d in docs]
        # A previous read in this turn must not bypass the restored file scope
        # through the tool cache, evidence references or the next saved outline.
        for (name, _), result in turn.cache.items():
            if name == "read_file" and result.get("data", {}).get("file", {}).get("id") not in live:
                return error("本轮已读取其他资料，请另发一条消息继续原任务。")
        turn.refs["work_files"] = live
    if docs:
        # Re-use only original document handles. A derived artifact never
        # yields access to its source files or to a different upload.
        agent_source_files._remember(turn, docs)
    turn.guard(lambda: _still_current(turn, row))
    turn.work = dict(row)
    # Keep the history separate from fresh proof. Changed files invalidate only
    # the checks bound to their exact revision, plus the dependent checks.
    available = {(d["id"], d["version"]) for d in docs}
    stale = [
        int(i)
        for i, p in row.get("proofs", {}).items()
        if p.get("file") and tuple(p["file"]) not in available
    ]
    if stale:
        graph.invalidate(turn, stale)
    recovered = await _recheck_files(turn, row, docs) if args.get("reuse_files") else []
    return dict(
        ok=True,
        data={
            "title": row["title"],
            "checks": row["checks"],
            "previously_verified": sorted(set(row["verified"]) - turn.refs.get("invalidated", set())),
            "stale": sorted(turn.refs.get("invalidated", set())),
            "dependencies": row.get("edges", []),
            "methods": row.get("methods", {}),
            "ready": graph.ready(row, turn.verified),
            "history_sources": row.get("proofs", {}),
            "recovered": recovered,
            "previous_reads": row["previous"],
            "method_hints": experience.recall(turn),
            "previous_failures": row.get("failures", {}),
            "available_file_ids": [d["id"] for d in docs],
            "unavailable_files": len(row["files"]) - len(docs),
            "note": "历史进度只供定位。需要事实时按原授权重新核实，不补授权、重复写入或改用其他文件。",
        },
    )


def stage(turn):
    """No delivery, no durable state. Bind only documents actually read."""
    row = turn.work
    if not row or not row.get("grant") or turn.written or turn.read_only or turn.receipt:
        return
    files = {d["id"]: d for d in row["files"]}
    for (name, _), result in turn.cache.items():
        if name != "read_file":
            continue
        meta = result.get("data", {}).get("file", {})
        ref = turn.refs.get("files", {}).get(meta.get("id"))
        if ref and not meta.get("copy"):
            files[ref["id"]] = ref
    invalid = turn.refs.get("invalidated", set())
    keep = set(row.get("verified", ())) - invalid
    proofs = {str(i): v for i, v in row.get("proofs", {}).items() if int(i) in keep}
    # Citations awaiting an independent check are not confirmed progress.
    accepted = turn.verified if turn.refs.get("accepted") else {}
    for i, (ref, quote) in accepted.items():
        proof = dict(turn.refs.get("provenance", {}).get(ref, {"tool": turn.evidence[ref][0]}))
        if "file" in proof and "offset" in proof:
            for index, text in enumerate(turn.refs.get("passages", {}).get(ref, [])):
                if quote in text:
                    proof["position"] = [index, text.index(quote), len(quote)]
                    break
        proofs[str(i)] = proof
    turn.req._method_candidate = experience.proposal(turn, accepted)
    turn.req._work_candidate = dict(
        row,
        files=list(files.values())[-8:],
        previous=sorted((set(row["previous"]) | turn.success) - INTERNAL)[:32],
        verified=sorted(keep | set(accepted)),
        proofs=proofs,
        stats=dict(
            calls=turn.calls,
            requests=turn.refs.get("requests", 0),
            reviews=turn.refs.get("reviews", 0),
            replans=turn.refs.get("replans", 0),
            level=turn.refs.get("level", 2),
            retries=turn.refs.get("retries", 0),
            ms=turn.refs.get("elapsed_ms", 0),
        ),
        traces=turn.refs.get("traces", [])[:32],
        fresh=sorted(accepted),
        failures=turn.refs.get("failures", {}),
    )


def confirm(app, req, result):
    row = getattr(req, "_work_candidate", None)
    if (
        not (row or getattr(req, "_compared_plans", None))
        or not owner(app.settings, req)
        or not result.receipts
        or result.state != "sent"
        or not app.valid(req)
    ):
        return
    project = app.memory.project_id(req)
    with app.db.transaction() as c:
        grant = _stamp(c, app, project)
        if not grant or (row and grant != row["grant"]):
            return
        delivery = c.execute(
            "SELECT incoming,receipts FROM chat_deliveries WHERE id=? AND scope=? AND sender=? AND state='sent'",
            (result.id, app.memory.scope, req.user_id),
        ).fetchone()
        if (
            not delivery
            or str(delivery["incoming"]) != str(req.message_id)
            or (list(map(str, json.loads(delivery["receipts"]))) != list(map(str, result.receipts)))
        ):
            return
        if getattr(req, "_compared_plans", None):
            from .tasks import bind_comparison

            bind_comparison(c, app, req, result, grant)
        if not row:
            return
        rows = _rows(c, app)
        prior = next((r for r in rows if r["id"] == row["id"]), None)
        if (prior["version"] if prior else 0) != row["version"]:
            return
        rows = [r for r in rows if r["id"] != row["id"]]
        rows.append(dict(row, version=row["version"] + 1, at=app.store.clock()))
        put(c, NS, app.memory.scope, rows[-CAP:])
        experience.record(c, app, row, getattr(req, "_method_candidate", None))


_LABEL = dict(type="string", minLength=2, maxLength=80)
TOOLS = [
    Tool(
        "work",
        "plan_work",
        "需多项查证的任务，提取原文短标题和 1 至 12 个原文核对项。dependencies 为依赖边，编号从 1 开始。涉及重要判断时使用 independent 独立复核。本轮只选一个计划。只保存送达后的进度索引，不启动后台任务。",
        dict(
            title=_LABEL,
            checks=dict(type="array", items=_LABEL, minItems=1, maxItems=graph.MAX_CHECKS, uniqueItems=True),
            dependencies=graph.EDGES,
            review=dict(type="string", enum=["auto", "independent"]),
        ),
        ["title", "checks"],
        plan,
        common=True,
    ),
    Tool(
        "work",
        "list_work",
        "列出本项目近七天进度，主人说继续或上次时按需查询。历史不是授权。",
        {},
        [],
        listing,
        common=True,
    ),
    Tool(
        "work",
        "resume_work",
        "按 list_work 的编号和版本恢复一个任务，只取目标、核对项与仍有效的文件编号。歧义先问。",
        dict(
            id=dict(type="string", pattern="^[0-9a-f]{12}$"),
            version=dict(type="integer", minimum=1),
            reuse_files=dict(
                type="boolean",
                description="需要原文件依据时可为真。仅从仍有效的原件版本重新定位旧引文，最多两次本地读取。",
            ),
        ),
        ["id", "version"],
        resume,
    ),
]
