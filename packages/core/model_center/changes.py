"""Revision-checked model settings. A review, an atomic write and a rollback use one validator."""

from __future__ import annotations

from contextlib import closing
from copy import copy
import json
import time

from packages.core.profile_errors import ProfileError
from packages.core.personal_delivery import put
from . import catalog, policy
from .routing import Snapshot, compatible, packed, scope_kind
from .tasks import TASKS

APPLY = "ui.model.apply"
LIMITS = "ui.model.qoder_limits"
REFRESH = "ui.model.refresh"
PROBE = "ui.model.probe"
OTHER_LIMITS = "ui.model.limits"
ACTIONS = {
    OTHER_LIMITS: (
        {"revision", "kind"},
        {"warn", "limit", "per_run", "gpt_daily_limit", "gpt_hourly_limit", "context", "concurrency"},
        True,
    ),
    APPLY: ({"revision"}, {"task", "scopes", "policy", "restore"}, True),
    LIMITS: ({"revision", "daily", "hourly"}, set(), True),
    REFRESH: ({"provider"}, set(), False),
    PROBE: ({"provider", "model", "capability"}, set(), True),
}


def validate_form(action, params):
    if not isinstance(params, dict) or len(packed(params)) > 12000:
        raise ProfileError("操作内容无效或过长。")
    required, optional, _ = ACTIONS[action]
    if not required <= params.keys() or params.keys() - (required | optional):
        raise ProfileError("请检查操作参数。")
    if action == OTHER_LIMITS:
        from . import stats

        return stats.validate_form(params)
    if action in (REFRESH, PROBE):
        if params["provider"] not in catalog.CLOUD:
            raise ProfileError("该服务不提供此操作。")
        if action == PROBE and (
            params["capability"] not in ("text", "json", "tools", "vision")
            or not catalog.model_id(params["model"])
        ):
            raise ProfileError("请选择有效的型号和待检测能力。")
        return
    if not isinstance(params["revision"], str) or len(params["revision"]) != 64:
        raise ProfileError("缺少当前配置版本，请刷新页面。", 409)
    if action == LIMITS:
        if not all(type(params[k]) is int and 0 <= params[k] <= 10000 for k in ("daily", "hourly")):
            raise ProfileError("请输入 0 到 10000 之间的整数。")
        if params["hourly"] > params["daily"]:
            raise ProfileError("每小时上限不能超过每日上限。")
        return
    if "restore" in params:
        if (
            set(params) != {"revision", "restore"}
            or type(params["restore"]) is not int
            or not 0 < params["restore"] < 2**63
        ):
            raise ProfileError("回退记录无效。")
        return
    if set(params) != {"task", "revision", "scopes", "policy"}:
        raise ProfileError("任务、作用范围、配置和版本必须齐全。")
    if not isinstance(params["task"], str) or params["task"] not in TASKS:
        raise ProfileError("任务不存在。")
    scopes = params["scopes"]
    if not (
        isinstance(scopes, list)
        and 1 <= len(scopes) <= 512
        and all(type(x) is str for x in scopes)
        and len(scopes) == len(set(scopes))
        and not ("global" in scopes and len(scopes) > 1)
    ):
        raise ProfileError("请选择一个全局或一组不重复的有效范围。")
    if params["policy"] is not None:
        policy.parse(TASKS[params["task"]], params["policy"])


def _entry(c, bot, rev):
    row = c.execute("SELECT changes FROM model_changes WHERE bot=? AND revision=?", (bot, rev)).fetchone()
    return json.loads(row[0]) if row else {}


def write_module(db, bot, params):
    if type(params.get("restore")) is int and 0 < params["restore"] < 2**63:
        with closing(db.connect()) as c:
            return policy.module_for(_entry(c, bot, params["restore"]).get("task"))
    return policy.module_for(params.get("task"))


def historical(c, snap, revision):
    if revision is None or revision >= snap.revision:
        return snap
    for (record,) in c.execute(
        "SELECT changes FROM model_changes WHERE bot=? AND revision>? ORDER BY revision DESC",
        (snap.bot, revision),
    ):
        entry = json.loads(record)
        for row in entry.get("routes", []):
            _replace(snap.routes, (row["scope"], row["task"]), row["before"])
        for row in entry.get("defaults", []):
            _replace(snap.rows, (row["namespace"], row["key"]), row["before"])
        for provider, model in entry.get("selected_before", {}).items():
            if provider in snap.providers:
                snap.providers[provider]["selected"] = model
    snap.revision = revision
    snap.base_chat = snap.get("chat_backend", "default", snap.facts["backend"])
    return snap


def _replace(mapping, key, value):
    if value is None:
        mapping.pop(key, None)
    else:
        mapping[key] = value


def history(c, snap):
    out = []
    for rev, at, doc in c.execute(
        "SELECT revision,changed_at,changes FROM model_changes WHERE bot=? ORDER BY revision DESC LIMIT 60",
        (snap.bot,),
    ):
        entry = json.loads(doc)
        can = bool(entry.get("task") in TASKS and entry.get("routes"))
        can = can and all(
            snap.routes.get((r["scope"], r["task"])) == r["after"] and r["scope"] in snap.scopes()
            for r in entry["routes"]
        )
        out.append(dict(revision=rev, at=at, summary=entry["summary"], revertible=can))
    return out


def _describe(r):
    p = r.policy
    suffix = f" · {p.effort}" if p.effort else ""
    if p.fallback == "backup":
        suffix += f" · 备用 {catalog.NAMES[p.backup_provider]} {p.backup_model}"
    elif p.fallback != "original":
        suffix += " · " + ("等待重试" if p.fallback == "wait" else "停止")
    if p.seconds:
        suffix += f" · {p.seconds} 秒"
    if p.input_limit or p.output_limit:
        suffix += f" · 输入 {p.input_limit or '默认'} / 输出 {p.output_limit or '默认'}"
    return f"{catalog.NAMES.get(p.provider, '停用')} {p.model or '—'}{suffix}（{r.origin}）"


def check_revision(snap, params):
    if snap.revision_token() != params["revision"]:
        raise ProfileError("模型设置、目录或授权已更新，请刷新后重新预览。", 409)


def plan(c, snap, params):
    validate_form(APPLY, params)
    check_revision(snap, params)
    rollback = "restore" in params
    if rollback:
        prior = _entry(c, snap.bot, params["restore"])
        if not prior.get("task") or not prior.get("routes"):
            raise ProfileError("该记录无法直接回退。", 409)
        spec = TASKS[prior["task"]]
        if any(snap.routes.get((r["scope"], r["task"])) != r["after"] for r in prior["routes"]):
            raise ProfileError("相关路由已再次修改，请重新选择。", 409)
        edits = {r["scope"]: r["before"] for r in prior["routes"]}
    else:
        spec = TASKS[params["task"]]
        edits = dict.fromkeys(params["scopes"], params["policy"])
    scopes = snap.scopes()
    rows = []
    changed = copy(snap)
    changed.routes = snap.routes.copy()
    for key, raw in edits.items():
        if key not in scopes or not compatible(spec, key):
            raise ProfileError("任务范围无效或授权已撤销。", 403)
        after = policy.validate(snap, spec, key, raw)
        before = snap.routes.get((key, spec.id))
        if before != after:
            rows.append(dict(scope=key, task=spec.id, before=before, after=after))
            _replace(changed.routes, (key, spec.id), after)
    if not rows:
        raise ProfileError("所选范围没有需要保存的变更。", 409)
    targets = list(edits)
    if targets == ["global"] and spec.scope != "global":
        targets += [k for k in scopes if scope_kind(k) == spec.scope]
    diff = []
    warnings = []
    for key in targets:
        old, new = snap.resolve(spec, key), changed.resolve(spec, key)
        if key in edits or (old.policy, old.origin) != (new.policy, new.origin):
            diff.append(dict(name=scopes[key]["name"], before=_describe(old), after=_describe(new)))
            if new.reason:
                warnings.append(scopes[key]["name"] + " · " + new.reason)
    if any(
        "qoder_cn" in (v.policy.provider, v.policy.backup_provider)
        for v in (changed.resolve(spec, k) for k in edits)
    ):
        warnings.append("选中任务的获准资料可能经内网交给 Qoder CN 云端处理并消耗订阅积分。")
    if len(targets) > len(diff):
        warnings.append(f"另有 {len(targets) - len(diff)} 个范围保留独立选择。")
    warnings.append("仅影响新任务，已在处理或重试的任务保留原型号。")
    summary = ("回退" if rollback else "更新") + f"「{spec.name}」的 {len(rows)} 处设置"
    return dict(summary=summary, affected=len(diff), changes=diff, warnings=warnings), dict(
        task=spec.id, summary=summary, routes=rows
    )


def preview(settings, db, params):
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        view, _ = plan(c, Snapshot(c, settings), params)
        return view


def save_record(c, bot, entry, op):
    revision = c.execute(
        "INSERT INTO model_changes(bot,operation,changed_at,changes) VALUES(?,?,?,?)",
        (bot, op, time.time(), packed(entry)),
    ).lastrowid
    for row in entry.get("routes", []):
        key = (bot, row["scope"], row["task"])
        if row["after"] is None:
            c.execute("DELETE FROM model_routes WHERE bot=? AND scope=? AND task=?", key)
        else:
            c.execute(
                "INSERT INTO model_routes VALUES(?,?,?,?,?) ON CONFLICT(bot,scope,task) DO UPDATE SET config=excluded.config,revision=excluded.revision",
                (*key, packed(row["after"]), revision),
            )
    return revision


def update(settings, db, action, params, op):
    validate_form(action, params)
    with db.transaction() as c:
        old = c.execute(
            "SELECT revision,changes FROM model_changes WHERE bot=? AND operation=?", (settings.bot_qq, op)
        ).fetchone()
        if old:
            return dict(message=json.loads(old[1])["summary"], data={"revision": old[0]})
        snap = Snapshot(c, settings)
        check_revision(snap, params)
        if action == LIMITS:
            values = {k: params[k] for k in ("daily", "hourly")}
            entry = dict(
                summary=f"更新 Qoder CN 上限，每日 {values['daily']} 次，每小时 {values['hourly']} 次",
                previous=snap.limits,
                limits=values,
            )
            put(c, "model_limits", snap.bot, values)
        elif action == OTHER_LIMITS:
            from . import stats

            entry = stats.apply(c, snap, params)
        elif action == APPLY:
            _, entry = plan(c, snap, params)
        else:
            raise ProfileError("未知模型操作。")
        revision = save_record(c, snap.bot, entry, op)
        return dict(message=entry["summary"], data=dict(revision=revision))
