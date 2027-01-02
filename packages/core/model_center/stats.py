"""Local, content-free model reports and revision-checked updates to existing quotas."""

from __future__ import annotations

import sqlite3
from contextlib import closing

from packages.core import chat_runtime, relay_v2
from packages.core.agent_metrics import MAX_REQUESTS, run_limit
from packages.core.personal_delivery import put
from packages.core.profile_errors import ProfileError
from packages.core.qwen_slots import effective_limit
from packages.core.relay_cache import RelayCache
from packages.platform.read_view import ProjectionPending

from . import meter
from .catalog import NAMES
from .routing import Snapshot
from .tasks import TASKS

# Existing chat runtime context sizes. A smaller deployment still reports its effective ceiling.
_CONTEXTS = (8192, 16384, 32768)
_FIELDS = {
    "agent": {"warn": (1, 100000), "limit": (0, 100000), "per_run": (1, MAX_REQUESTS)},
    "relay": {"gpt_daily_limit": (0, 1000), "gpt_hourly_limit": (0, 100)},
    "qwen": {"context": (1024, 1048576), "concurrency": (1, 8)},
}
ACTION = ({"revision", "kind"}, set().union(*_FIELDS.values()), True)


def usage(settings, db, scope="global", days=7, *, task="", provider="", model="", now=None):
    if scope == "":
        scope = "global"
    if type(days) is not int or days not in (1, 7, 30):
        raise ProfileError("请选择今天、7 天或 30 天。")
    if not all(isinstance(v, str) for v in (scope, task, provider, model)):
        raise ProfileError("用量筛选项无效。")
    if task and task not in TASKS:
        raise ProfileError("任务不存在。")
    if provider and provider not in NAMES and provider != "unknown":
        raise ProfileError("提供方不存在。")
    if model and not meter.safe_model(model):
        raise ProfileError("型号无效。")
    with closing(db.connect()) as conn:
        conn.execute("BEGIN")
        snapshot = Snapshot(conn, settings, now=now)
        authorized = snapshot.scopes()
        if scope not in authorized:
            raise ProfileError("当前范围不存在或已撤销授权。", 403)
        return meter.report(
            conn,
            settings.bot_qq,
            scope,
            days,
            task=task,
            provider=provider,
            model=model,
            now=snapshot.now,
            allowed_scopes=authorized,
        )


def _relay_counts(settings, day, hour):
    # The relay ledger lives in a separate per-bot database. Opening the normal
    # write-capable RelayCache would initialize/upgrade it on a console GET.
    cache = RelayCache(settings)
    try:
        if not cache.path.exists():
            return None, None
        with cache._projection() as conn:
            row = conn.execute(
                """SELECT coalesce(sum(requests),0),coalesce(sum(requests) FILTER(WHERE hour_bucket=?),0)
                   FROM relay_model_usage WHERE owner=? AND day=? AND model='gpt'""",
                (hour, cache.owner, day),
            ).fetchone()
            return row[0], row[1]
    except (sqlite3.Error, OSError, ProjectionPending):
        return None, None


def _qwen(snapshot):
    controls = snapshot.get("chat_controls", snapshot.bot, {})
    max_context = snapshot.facts["context"]
    max_concurrency = snapshot.facts["concurrency"]
    context = controls.get("context", chat_runtime.DEFAULTS["context"])
    if type(context) is not int or context not in _CONTEXTS:
        context = chat_runtime.DEFAULTS["context"]
    return {
        "context": min(context, max_context),
        "contexts": sorted(
            {limit for limit in _CONTEXTS if limit <= max_context} | {min(context, max_context)}
        ),
        "max_context": max_context,
        "concurrency": effective_limit(controls, max_concurrency),
        "max_concurrency": max_concurrency,
    }


def limits(settings, db, *, now=None):
    """Current configured limits and admissions, independent of historical usage filters."""
    with closing(db.connect()) as conn:
        conn.execute("BEGIN")
        snap = Snapshot(conn, settings, now=now)
        day, hour = relay_v2.bj_day_and_hour(snap.now)
        agent = snap.get("agent_limits", snap.owner, {})
        used = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_usage'").fetchone():
            row = conn.execute(
                "SELECT requests FROM agent_usage WHERE bot=? AND owner=? AND day=?",
                (settings.bot_qq, settings.owner_qq, day),
            ).fetchone()
            used = row[0] if row else 0
        qoder = meter.qoder_counts(conn, now=snap.now)
    daily, hourly = _relay_counts(settings, day, hour)
    return {
        "revision": snap.revision_token(),
        "agent": dict(
            warn=agent.get("warn", 40), limit=agent.get("limit", 0), per_run=run_limit(agent), used=used
        ),
        "relay": dict(
            gpt_daily_limit=snap.v2["gpt_daily_limit"],
            gpt_hourly_limit=snap.v2["gpt_hourly_limit"],
            daily_used=daily,
            hourly_used=hourly,
        ),
        "qwen": _qwen(snap),
        "qoder": dict(
            daily=snap.limits.get("daily"),
            hourly=snap.limits.get("hourly"),
            daily_used=qoder["daily"],
            hourly_used=qoder["hourly"],
            active=qoder["active"],
        ),
    }


def validate_form(params):
    if not isinstance(params, dict) or not isinstance(params.get("kind"), str):
        raise ProfileError("请选择要调整的限额。")
    fields = _FIELDS.get(params["kind"])
    if not fields or set(params) != {"revision", "kind", *fields}:
        raise ProfileError("请只提交该项限额的完整参数。")
    if not isinstance(params["revision"], str) or len(params["revision"]) != 64:
        raise ProfileError("请重新读取当前限额。", 409)
    for key, (lo, hi) in fields.items():
        if type(params[key]) is not int or not lo <= params[key] <= hi:
            raise ProfileError(f"请输入 {lo} 至 {hi} 之间的整数。", 422)


def apply(c, snap, params):
    """Called inside changes.update's write transaction, with a fresh Snapshot and a job receipt."""
    validate_form(params)
    if params["revision"] != snap.revision_token():
        raise ProfileError("模型配置已变化，请刷新后再修改。", 409)
    kind = params["kind"]
    values = {k: params[k] for k in _FIELDS[kind]}
    ns, key = {
        "agent": ("agent_limits", snap.owner),
        "relay": ("relay", snap.owner),
        "qwen": ("chat_controls", snap.bot),
    }[kind]
    raw = snap.rows.get((ns, key), {})
    if not isinstance(raw, dict):
        raise ProfileError("原配置无法读取，请先核对。", 409)
    if kind == "agent":
        # An absent per_run means the existing hard cap; do not discard unknown settings.
        updated = {**raw, **values}
        if updated["per_run"] == MAX_REQUESTS:
            updated.pop("per_run")
        summary = f"更新后台 GPT 限额，每日 {values['limit']} 次（0 表示不限），每轮 {values['per_run']} 次"
    elif kind == "relay":
        if not isinstance(raw.get("v2", {}), dict):
            raise ProfileError("搬运设置无法读取，请先核对。", 409)
        # A quota-only edit must preserve grant versions, scoring versions and operational flags.
        updated = {"sources": {}, "rules": {}, "probe": {}, "blind": {}, "revision": 0, **raw}
        updated["v2"] = {**raw.get("v2", {}), **values}
        summary = (
            f"更新搬运 GPT 限额，每日 {values['gpt_daily_limit']} 次，每小时 {values['gpt_hourly_limit']} 次"
        )
    else:
        qwen = _qwen(snap)
        if values["concurrency"] > qwen["max_concurrency"] or values["context"] not in qwen["contexts"]:
            raise ProfileError("上下文或并发超出当前 Qwen 服务支持的范围。", 422)
        # Keep the same legal chat_controls values when the installed ceiling lies between windows.
        updated = {**raw, "concurrency": values["concurrency"]}
        if qwen["context"] != values["context"]:
            updated["context"] = values["context"]
        summary = f"更新 Qwen 上下文为 {values['context']} Token，并发上限为 {values['concurrency']}"
    put(c, ns, key, updated)
    return {"summary": summary, "kind": kind, "limits": values}
