"""Typed cross-domain reconciliation. A title is never authority to modify a task."""

from __future__ import annotations

import json
from contextlib import closing

from .goal_screen import LABELS
from packages.core import agent_action_review as review
from packages.core import goal_dialogue, patrol, patrol_schedule, task_inventory
from packages.core.personal_delivery import put


def _rule(turn, plan):
    from packages.core.agent_actions import _at, _sources

    app = turn.app
    (kind,) = plan
    params = dict(plan[kind])
    params["sources"] = _sources(turn, params.get("sources", []))
    if kind == "goal":
        params.setdefault("screening", "semantic")
        for key in ("starts", "ends"):
            if key in params:
                params[key] = _at(params[key])
        spec = app.goals._spec(params)
        params.update(starts=spec["starts"], ends=spec["ends"])
    else:
        params["schedule"] = schedule = dict(params["schedule"])
        for key in ("once", "until"):
            if key in schedule:
                schedule[key] = _at(schedule[key])
        spec = patrol.validate(app.settings, app.db, params, app.store.clock())
        if spec["schedule"]["once"]:
            raise ValueError("批量核对和调整仅用于周期计划，单次请用 create_patrol。")
    return kind, params, spec


def _name(spec):
    return spec.get("objective") or spec["title"]


def _describe(kind, spec):
    if kind == "patrol":
        return spec["title"] + "\n" + patrol.describe(spec)
    return "\n".join(
        [
            spec["objective"],
            spec["condition"],
            *([LABELS[spec["screening"]]] if spec.get("screening") in LABELS else []),
            f"北京时间 {patrol_schedule.stamp(spec['starts'])} 至 {patrol_schedule.stamp(spec['ends'])}",
            f"间隔 {spec['normal_minutes']} 分钟，临期 {spec['fast_minutes']} 分钟",
            *[goal_dialogue._scope(src) for src in spec["sources"]],
        ]
    )


def _signature(spec, skip=()):
    """Compare bound selectors, mode, cadence and expiry independent of source order."""
    if not spec.get("sources"):
        return None  # Two reminders at 08:00 can be wholly unrelated.
    value = {k: v for k, v in spec.items() if k not in {"title", "objective", *skip}}
    value["sources"] = sorted(json.dumps(s, sort_keys=True) for s in spec["sources"])
    return json.dumps(value, sort_keys=True)


def _existing(turn, rows, kind, spec, original, project):
    """Compare live plans including grants, not just a normalized display name."""
    same, conflicts, related = [], [], []
    skip = {"starts", "ends"} - original.keys() if kind == "goal" else set()
    signature = _signature(spec, skip)
    for row in rows:
        if row["kind"] != kind:
            continue
        if kind == "patrol":
            job = turn.app.store.get(row["id"])
            if job["project_id"] != project:
                continue
            current = json.loads(job["spec"])
        else:
            with closing(turn.app.db.connect()) as c:
                job = turn.app.goals.get(c, row["id"], row["version"])
                current = job["spec"]
        # An omitted start or end never implicitly renews an existing subscription.
        renamed = _name(current).strip().casefold() != _name(spec).strip().casefold()
        if renamed and (not signature or signature != _signature(current, skip)):
            continue
        if job["version"] != row["version"] or row["state"] not in {job["state"], "unavailable"}:
            raise ValueError("任务已变化，请重新核对。")
        if renamed:
            related.append(dict(row, current_spec=current))
            continue
        equal = all(current.get(k) == value for k, value in spec.items() if k not in skip)
        dest = same if equal and row["state"] != "unavailable" else conflicts
        # Retain the actual dates for a repeated approval, never fresh defaults.
        dest.append(dict(row, current_spec=current))
    if same:
        return "existing", same
    if conflicts:
        return "conflict", conflicts
    return ("possible_duplicate", related) if related else ("missing", [])


async def candidates(turn, rows, kind, spec, original, project):
    status, matches = _existing(turn, rows, kind, spec, original, project)
    if status != "missing" or not spec.get("sources"):
        return status, matches
    # Optional local similarity over safe titles only. No network or new permission.
    sem = getattr(turn.app.memory, "semantic", None)
    if not getattr(sem, "ready", False):
        return status, matches
    others = [
        r
        for r in rows
        if r["kind"] == kind and (kind != "patrol" or turn.app.store.get(r["id"])["project_id"] == project)
    ][:24]
    if others:
        titles = [task_inventory._title(_name(spec), turn.app.settings, kind), *[r["title"] for r in others]]
        vectors = await sem._encode(titles, 0.16)
        if vectors is not None:
            close = [
                row for row, vec in zip(others, vectors[1:], strict=True) if float(vec @ vectors[0]) >= 0.93
            ]
            if close:
                return "possible_duplicate", close
    return status, matches


async def _compare(turn, plans):
    from packages.core.agent_actions import _project

    project = _project(turn)
    rows = task_inventory.items(turn.app, recurring=True)
    seen, results = set(), []
    for plan in plans:
        kind, params, spec = _rule(turn, plan)
        signature = _signature(spec, {"starts", "ends"} - plan[kind].keys() if kind == "goal" else ())
        if signature and signature in seen:
            raise ValueError("同批有来源和规则相同的计划，请先核对重复项。")
        if signature:
            seen.add(signature)
        key = kind, _name(spec).strip().casefold()
        if key in seen:
            raise ValueError("同批有同名计划，请先合并或区分。")
        seen.add(key)
        status, matches = await candidates(turn, rows, kind, spec, plan[kind], project)
        results.append((kind, params, spec, status, matches))
    return project, results


async def compare(turn, args):
    project, results = await _compare(turn, args["plans"])
    turn.req._compared_plans = dict(
        plans=args["plans"],
        project=project,
        titles=[_name(row[2]) for row in results],
        sources=[row[2]["sources"] for row in results],
    )
    return dict(
        ok=True,
        data=[
            dict(
                index=i,
                kind=kind,
                title=_name(spec),
                status=status,
                matches=[task_inventory.describe(m) for m in matches],
            )
            for i, (kind, _, spec, status, matches) in enumerate(results, 1)
        ],
    )


def bind_comparison(c, app, req, result, grant):
    """Reuse the short preview lifetime. The reserved key is not an approval token."""
    compared = getattr(req, "_compared_plans", None)
    if not grant or not compared or compared["project"] != grant[0]:
        return
    if not all(title in result.text for title in compared["titles"]):
        return
    drafts = review._drafts(c, app)
    drafts["comparison"] = dict(
        **compared,
        mid=f"compare:{req.message_id}",
        grant=grant,
        expires=app.store.clock() + review.TTL,
        delivery=result.id,
    )
    put(c, review.DRAFTS, app.memory.scope, drafts)


def previous(turn):
    """Only the exact delivered comparison, not the text of a forwarded quote."""
    from packages.agent.work import _stamp

    app, req = turn.app, turn.req
    project = app.memory.project_id(req)
    quote = str(req.reply_message_id or "")
    if req.quoted_text and not quote:
        return None
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        draft = review._drafts(c, app).get("comparison")
        if not draft:
            return None
        deliveries = c.execute(
            """SELECT id,state FROM chat_deliveries WHERE scope=? AND sender=?
               AND (?='' OR EXISTS(SELECT 1 FROM json_each(receipts) WHERE CAST(value AS TEXT)=?))
               ORDER BY created_at DESC,rowid DESC LIMIT 2""",
            (app.memory.scope, req.user_id, quote, quote),
        ).fetchall()
        if not deliveries or draft["delivery"] != deliveries[0]["id"]:
            return None
        if (
            quote
            and c.execute(
                """SELECT 1 FROM personal_receipts WHERE mid=? UNION ALL
               SELECT 1 FROM agent_goal_replies WHERE bot=? AND owner=? AND mid=? LIMIT 1""",
                (quote, *app.store.scope, quote),
            ).fetchone()
        ):
            raise ValueError("引用回执不唯一，请重新核对。")
        if (
            deliveries[0]["state"] != "sent"
            or (quote and len(deliveries) != 1)
            or _stamp(c, app, project) != draft["grant"]
        ):
            raise ValueError("核对回执或项目已变化，请重新核对。")
    if [_rule(turn, p)[2]["sources"] for p in draft["plans"]] != draft["sources"]:
        raise ValueError("计划来源已变化，请重新核对。")
    return draft["plans"]


async def prepare(turn, args):
    if not args["add_missing"]:
        return await compare(turn, args)
    project, results = await _compare(turn, args["plans"])
    app = turn.app
    lines, pending = [], False
    # Validate the complete batch before creating any drafts. One command per
    # slot gives the existing domain stores a durable idempotency key.
    for i, (kind, params, spec, status, matches) in enumerate(results, 1):
        if matches:
            label = {"existing": "已有", "possible_duplicate": "疑似重复，未新增"}.get(
                status, "同名规则不同或不可用，未新增"
            )
            details = [task_inventory.describe(m) for m in matches]
            if status == "existing" and len(matches) == 1 and matches[0]["state"] == "awaiting":
                match = matches[0]
                verb = "确认目标" if kind == "goal" else "确认任务"
                details += [
                    _describe(kind, match["current_spec"]),
                    f"发送「{verb} {match['id']} {match['version']}」后启动。",
                ]
                pending = True
            lines.append(f"{i}. {label} · " + "\n".join(details))
            continue
        mid = f"{turn.mid}:plan:{i}"
        if not turn.allowed():
            raise ValueError("任务授权已变化，请重新核对。")
        try:
            if kind == "goal":
                item = app.goals.create(params, mid)
                if item["state"] != "awaiting":
                    lines.append(f"{i}. 已有目标 #{item['id']}，未重复创建。")
                    continue
                text = (
                    f"目标 #{item['id']} · {_name(spec)}\n发送「确认目标 {item['id']} {item['version']}」。"
                )
            else:
                text = patrol.save(app.store, params, mid, project=project, epoch=app.memory.epoch())
            pending = True
            lines.append(f"{i}. {text}" if kind == "patrol" else f"{i}. {_describe(kind, spec)}\n{text}")
        except ValueError as exc:
            lines.append(f"{i}. 未生成预览 · {str(exc)[:100]}")
    text = "\n\n".join(lines)
    if len(text) > 2900:
        text = "\n".join(line.splitlines()[0][:140] for line in lines)
        text += "\n完整规则请在管理页逐项核对后确认。"
    return review.receipt("本轮未启动新任务。请逐项核对。\n" + text, pending=pending)


async def revise(turn, args):
    kind, params, spec = _rule(turn, args["plan"])
    item = review.task(turn.app, args["id"])
    if item["kind"] != kind or item["version"] != args["version"]:
        raise ValueError("任务类型或版本已变化，请重新核对。")
    if item["state"] not in {"paused", "queued", "awaiting"} or item.get("unknown"):
        raise ValueError("仅能调整未在执行且结果明确的计划。")
    previous = item["spec"] if kind == "goal" else json.loads(item["spec"])
    if previous.get("links") or previous.get("template") or previous.get("schedule", {}).get("once"):
        raise ValueError("关联计划、专用模板和单次任务请到管理页调整。")
    data = dict(
        id=item["id"], version=item["version"], state=item["state"], kind=kind, params=params, spec=spec
    )
    return review.preview(
        turn,
        "revise_task",
        data,
        f"替换 #{item['id']} v{item['version']} · {item['title']}\n确认后旧计划停止，重建检查基线，新计划需另行确认启动。\n"
        + _describe(kind, spec),
    )


def apply_revision(app, req, data, mid):
    identifier, version = data["id"], data["version"]
    item = review.task(app, identifier)
    if any(item[k] != data[k] for k in ("kind", "state", "version")) or item.get("unknown"):
        raise ValueError("计划已变化，未修改。")
    params = data["params"]
    if item["kind"] == "goal":
        if app.goals._spec(params) != data["spec"]:
            raise ValueError("来源或权限已变化，请重新预览。")
        updated = app.goals.create(params, mid, goal_id=identifier, version=version)
        return goal_dialogue._summary(app, req, updated)
    if patrol.validate(app.settings, app.db, params, app.store.clock()) != data["spec"]:
        raise ValueError("来源或权限已变化，请重新预览。")
    return patrol.save(app.store, params, mid, identifier=identifier, version=version)
