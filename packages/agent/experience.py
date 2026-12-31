"""Anonymous method outcomes scoped to one owner's project and grants.

Never persist arguments, result text, exception messages, or a retry request.
"""

from __future__ import annotations

from contextlib import closing
import re

from packages.core.personal_delivery import state, put

NS = "agent_work_methods"
TTL = 180 * 86400
LIMIT = 48
HINTS = {
    "unavailable": "核对来源或改用其他已授权资料。",
    "permission": "不要扩大权限。说明缺失授权。",
    "invalid": "更正参数或目标，勿重复原调用。",
    "network": "确认请求状态后再决定是否重试。",
    "missing": "检查留档、资料版本或其他已授权来源。",
    "uncertain": "需要核对原回执，不得自动重试。",
    "repeat": "本轮相同调用已失败，换方法或请主人补充资料。",
    "unsupported": "引文与结论不一致，重新核对来源。",
}


def classify(message):
    for key, pattern in (
        ("uncertain", r"状态不明|待核对|尚未确认"),
        ("permission", r"权限|授权|登录|无权"),
        ("invalid", r"参数|格式|编号|不符合"),
        ("network", r"连接|网络|超时"),
        ("missing", r"未找到|没有|找不到|过期|失效"),
    ):
        if re.search(pattern, str(message)):
            return key
    return "unavailable"


def failed(turn, tool, key, result, code=None):
    code = code or classify(result.get("error", ""))
    if (
        not tool.write
        and tool.category != "work"
        and tool.name not in {"discover_tools", "read_private_context"}
    ):
        turn.refs.setdefault("failed_calls", {})[key] = code
        if turn.work:
            turn.refs.setdefault("failures", {})[tool.name] = code
    return dict(result, reason=code, next_action=HINTS[code])


def rows(c, scope, now):
    return [r for r in state(c, NS, scope, []) if 0 <= now - r["at"] < TTL]


def recall(turn):
    grant = turn.work.get("grant")
    if not grant:
        return []
    app = turn.app
    with closing(app.db.connect()) as c:
        if not app.memory._options(c)["learning"]:
            return []
        choices = rows(c, app.memory.scope, app.store.clock())
    return [
        {
            "if_failed": r["tool"],
            "reason": r["code"],
            "try": r["alternative"],
            "successes": r["successes"],
            "failures": r["failures"],
        }
        for r in reversed(choices)
        if r["grant"] == grant
        and r["successes"] > r["failures"]
        and all(n in turn.catalog and turn.enabled(turn.catalog[n]) for n in (r["tool"], r["alternative"]))
    ][:3]


def proposal(turn, accepted):
    """Only a reviewed recovery using a distinct source can become a hint."""
    errors = turn.refs.get("failures", {})
    validated = {turn.evidence[ref][0] for ref, _ in accepted.values()}
    ordered = turn.refs.get("read_order", [])
    updates = []
    for tool, code in errors.items():
        for alt in validated:
            if (
                alt != tool
                and tool in ordered
                and alt in ordered
                and ordered.index(alt) > ordered.index(tool)
                and turn.catalog[alt].category == turn.catalog[tool].category
                and turn.refs.get("method_steps", {}).get(tool) == turn.refs.get("method_steps", {}).get(alt)
            ):
                updates.append([tool, code, alt])
    return dict(methods=updates[:4], failed=list(errors)[:12], success=list(validated)[:12])


def record(c, app, row, update):
    if not update or not app.memory._options(c)["learning"]:
        return
    now, scope = app.store.clock(), app.memory.scope
    saved = rows(c, scope, now)
    grant = row["grant"]
    for item in saved:
        if item["grant"] == grant and item["alternative"] in update["failed"]:
            item["failures"] += 1
    for tool, code, alt in update["methods"]:
        old = next(
            (
                r
                for r in saved
                if (r["grant"], r["tool"], r["code"], r["alternative"]) == (grant, tool, code, alt)
            ),
            None,
        )
        if old:
            saved.remove(old)
        else:
            old = dict(grant=grant, tool=tool, code=code, alternative=alt, successes=0, failures=0)
        saved.append(dict(old, at=now, successes=old["successes"] + 1))
    if saved:
        put(c, NS, scope, saved[-LIMIT:])
