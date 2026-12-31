"""A small dependency graph for owner checks. Edges never authorize an operation."""

from __future__ import annotations

import re
from packages.core.agent_registry import Tool, error

MAX_CHECKS = 12
MAX_REPLANS = 3
_INDEX = dict(type="integer", minimum=1, maximum=MAX_CHECKS)
_INDICES = dict(type="array", items=_INDEX, uniqueItems=True, maxItems=MAX_CHECKS)
EDGES = dict(
    type="array",
    maxItems=MAX_CHECKS,
    items=dict(
        type="object",
        additionalProperties=False,
        required=["step", "after"],
        properties=dict(step=_INDEX, after=_INDICES),
    ),
)


def validate(size, edges):
    parents = {}
    for edge in edges:
        index, deps = edge["step"], edge["after"]
        if index in parents or any(type(i) is not int or not 1 <= i <= size for i in [index, *deps]):
            raise ValueError("步骤必须唯一且位于本次核对范围。")
        parents[index] = set(deps)
    remaining = set(range(1, size + 1))
    while remaining:
        ready = {i for i in remaining if not parents.get(i, set()).intersection(remaining)}
        if not ready:
            raise ValueError("步骤存在循环依赖，未修改计划。")
        remaining -= ready
    return [{"step": i, "after": sorted(deps)} for i, deps in sorted(parents.items()) if deps]


def descendants(row, changed):
    changed = set(changed)
    for _ in row["checks"]:
        old = len(changed)
        changed.update(e["step"] for e in row.get("edges", []) if changed.intersection(e["after"]))
        if len(changed) == old:
            break
    return changed


def ready(row, done):
    blocked = {e["step"] for e in row.get("edges", []) if not set(e["after"]) <= set(done)}
    return [i for i in range(1, len(row["checks"]) + 1) if i not in blocked and i not in done]


def invalidate(turn, steps):
    invalid = descendants(turn.work, steps)
    for i in invalid:
        turn.verified.pop(i, None)
    turn.refs.setdefault("invalidated", set()).update(invalid)
    return invalid


def bindable(tool):
    return (
        not tool.write
        and not tool.exclusive
        and tool.name not in {"read_private_context", "discover_tools"}
        and tool.category != "work"
    )


def bind(turn, tool, args, number):
    if not turn.work or not bindable(tool) or not isinstance(args, dict) or "work_step" not in args:
        return
    step = args.pop("work_step")
    if type(step) is not int or step not in ready(turn.work, turn.verified):
        raise ValueError("请先完成依赖项或使用 revise_work 重开已核对的步骤。")
    if turn.work.get("methods", {}).get(str(step), tool.name) != tool.name:
        raise ValueError("该步骤已指定其他读取工具，请先调整方法。")
    turn.refs.setdefault("steps", {})[number] = step


def status(turn):
    row = turn.work
    return dict(
        checks=row["checks"],
        dependencies=row.get("edges", []),
        methods=row.get("methods", {}),
        ready=ready(row, turn.verified),
        checked=sorted(turn.verified),
        replans=turn.refs.get("replans", 0),
    )


async def revise(turn, args):
    from .work import _label

    if not turn.work or not args or turn.refs.get("replans", 0) >= MAX_REPLANS:
        return error("需要已选计划，每轮最多调整三次。")
    row = turn.work
    before = row["checks"]
    # Replacing a checklist is allowed only when the owner explicitly dropped
    # the original item. A model cannot evade a failed review by erasing it.
    remove = set(args.get("remove", []))
    redo = set(args.get("redo", []))
    if any(type(i) is not int or not 1 <= i <= len(before) for i in remove | redo):
        return error("请按当前步骤编号操作。")
    for i in remove:
        if str(i) in row.get("methods", {}):
            continue
        if not re.search(
            r"(?:取消|删掉|跳过|移除|不用查|不再核对)\s*[「“]?" + re.escape(before[i - 1]), turn.req.text
        ):
            return error("删项需要主人本条明确说明要移除的核对项。")
    kept = {i: s for i, s in enumerate(before, 1) if i not in remove}
    mapping = {i: new for new, i in enumerate(kept, 1)}
    labels = [*kept.values(), *[_label(turn, label) for label in args.get("add", [])]]
    methods = {str(mapping[int(i)]): name for i, name in row.get("methods", {}).items() if int(i) in mapping}
    if len(methods) == len(labels):
        return error("需保留至少一项主人目标。")
    for name in args.get("via", []):
        tool = turn.catalog.get(name)
        if not tool or not bindable(tool) or not turn.enabled(tool):
            return error("只能追加当前已授权的只读方法。")
        labels.append("补查 · " + name)
        methods[str(len(labels))] = name
    if not 1 <= len(labels) <= MAX_CHECKS or not all(labels) or len(set(labels)) != len(labels):
        return error("新增项须来自当前委托。核对项不能重复或为空。")
    old_edges = row.get("edges", [])
    edges = [
        dict(step=mapping[e["step"]], after=[mapping[d] for d in e["after"] if d in mapping])
        for e in old_edges
        if e["step"] in mapping
    ]
    try:
        updated = validate(len(labels), args.get("dependencies", edges))
    except ValueError as exc:
        return error(str(exc))
    if not redo and before == labels and old_edges == updated:
        return error("没有需要调整的步骤。")
    old = {e["step"]: e["after"] for e in edges}
    new = {e["step"]: e["after"] for e in updated}
    dirty = descendants(row, redo | remove)
    row.update(checks=labels, edges=updated, methods=methods)
    changed = descendants(
        row,
        {mapping[i] for i in dirty if i in mapping}
        | {i for i in old.keys() | new.keys() if old.get(i) != new.get(i)},
    )
    valid = {i: j for i, j in mapping.items() if j not in changed}
    row["verified"] = [valid[i] for i in row.get("verified", []) if i in valid]
    row["proofs"] = {str(valid[int(i)]): p for i, p in row.get("proofs", {}).items() if int(i) in valid}
    turn.verified = {valid[i]: v for i, v in turn.verified.items() if i in valid}
    for ref, meta in turn.refs.get("provenance", {}).items():
        step = meta.get("step")
        if step is not None:
            if step not in valid:
                turn.refs.setdefault("obsolete", set()).add(ref)
            else:
                meta["step"] = valid[step]
    for key, step in list(turn.refs.get("step_keys", {}).items()):
        if step not in valid:
            turn.cache.pop(key, None)
            turn.refs.get("failed_calls", {}).pop(key, None)
            del turn.refs["step_keys"][key]
        else:
            turn.refs["step_keys"][key] = valid[step]
    turn.refs["invalidated"] = changed | {
        mapping[i] for i in turn.refs.get("invalidated", ()) if i in mapping
    }
    turn.refs["replans"] = turn.refs.get("replans", 0) + 1
    return dict(ok=True, data=status(turn))


TOOL = Tool(
    "work",
    "revise_work",
    "调整本轮计划。redo 指定需重核的原编号，其下游自动失效。add 追加主人本条原文短语，via 可按需追加只读工具子步骤，remove 只可移除补查方法或主人明确取消的项。dependencies 是调整后完整依赖图。不会执行操作。",
    dict(
        redo=_INDICES,
        via=dict(
            type="array",
            items=dict(type="string", minLength=1, maxLength=100),
            uniqueItems=True,
            maxItems=MAX_CHECKS,
        ),
        remove=_INDICES,
        add=dict(type="array", items=dict(type="string", minLength=2, maxLength=80), maxItems=MAX_CHECKS),
        dependencies=EDGES,
    ),
    [],
    revise,
    common=True,
    cacheable=False,
)
