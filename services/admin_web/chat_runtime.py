"""Group runtime measurements and global content-free feature counts."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from . import memory_diagnostics
from packages.core import chat_runtime
from packages.core.compaction_queue import ERRORS
from packages.core.hybrid_state import TASKS
from packages.core.profile_memory import ProfileError, number, packed, state
from packages.core.quality_trends import AUX, QWEN, TIMEOUT, qwen_counts
from packages.core.quality_trends import BYPASS as BYPASS  # Re-exported for memory_center.
from packages.core.semantic_memory import ACTIVE, DIM, MODEL

DAY = 86400
CONTEXTS = (8192, 16384, 32768)
THINKING = ("auto", "none", "template", "stream", "default")
TASK_KEYS = {"qwen_"+key: title for key, title in TASKS.items()}
FOREGROUND = {"qwen_"+key for key in AUX}
ROUTED = {"qwen", "qwen_background", *TASK_KEYS}
SUCCESS = {"hit", "sent", "done", "success", "ok", "ignored", "quiet_saved", "quiet_ignored"}
REASONS = ERRORS | SUCCESS | QWEN | {
    "probe_failed", "provider_error", "failed", "uncertain", "expired", "fallback",
    "cancelled", "unknown", "revoked", "disabled", "length", "miss",
}


class _Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict[str, object]


def _valid(key, value):
    if key in chat_runtime.FLAGS:
        return type(value) is bool
    if key in chat_runtime.RANGES:
        lo, hi = chat_runtime.RANGES[key]
        return type(value) is int and lo <= value <= hi
    if key == "context":
        return type(value) is int and value in CONTEXTS
    return key == "thinking" and value in THINKING


def _scope(bot, gid):
    return f"{bot}:group:{gid}" if gid else str(bot)


def _groups(conn, settings, gid):
    allowed = state(conn, "access", "groups", settings.group_ids) or []
    gids = sorted({g for g in allowed if type(g) is int and 0 < g < 2**63})
    if gid and gid not in gids:
        raise HTTPException(403, "此群未获准。")
    return gids


def _permitted_keys(gid):
    return set(chat_runtime.DEFAULTS) - ({"private_delay"} if gid else set())


def _settings(conn, bot, gid):
    keys = _permitted_keys(gid)
    current = state(conn, "chat_controls", _scope(bot, gid), {})
    defaults = state(conn, "chat_controls", str(bot), {}) if gid else {}
    values = {k: chat_runtime.DEFAULTS[k] for k in keys}
    for source in (defaults, current):
        values.update({k: v for k, v in source.items() if k in keys and _valid(k, v)})
    return {"values": values, "overrides": sorted(keys.intersection(current)),
            "ranges": {k: r for k, r in chat_runtime.RANGES.items() if k in keys},
            "contexts": CONTEXTS, "thinking": THINKING}


def _update(db, settings, gid, changes):
    if not changes or set(changes) - _permitted_keys(gid):
        raise HTTPException(422, "只可修改本页列出的设置。")
    if any(value is not None and not _valid(key, value) for key, value in changes.items()):
        raise HTTPException(422, "请输入范围内的整数或选择可用选项。")
    bot = settings.bot_qq
    with db.transaction() as conn:
        _groups(conn, settings, gid)
        scope = _scope(bot, gid)
        current = state(conn, "chat_controls", scope, {})
        for key, value in changes.items():
            if value is None:
                current.pop(key, None)  # Inherit future global changes, too.
            else:
                current[key] = value
        if current:
            conn.execute("INSERT OR REPLACE INTO state VALUES('chat_controls',?,?)", (scope, packed(current)))
        else:
            conn.execute("DELETE FROM state WHERE namespace='chat_controls' AND key=?", (scope,))
        if "memory_processing" in changes and _has(conn, "group_context_archives"):
            # Also invalidate work if pause and resume both happen during a model call.
            conn.execute("UPDATE group_context_archives SET lease='',lease_until=0 "
                         "WHERE bot=? AND (?=0 OR gid=?) AND lease!=''", (bot, gid, gid))
        if gid and changes.get("relations") is False and _has(conn, "interaction_authors"):
            conn.execute("DELETE FROM interaction_authors WHERE bot=? AND gid=?", (bot, gid))
        return _settings(conn, bot, gid)


def _has(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _quantiles(histogram):
    # Nearest-rank percentiles on measured samples only. Avoid expanding a month of repeated timings.
    total = sum(histogram.values())
    result = {"samples": total, "p50": None, "p95": None}
    seen = 0
    for value, count in sorted(histogram.items()):
        seen += count
        for p in (50, 95):
            key = f"p{p}"
            if result[key] is None and seen >= math.ceil(total*p/100):
                result[key] = value
    return result


def _numeric(value):
    return type(value) in (float, int) and 0 <= value <= 2**53-1


class _Stats:
    def __init__(self):
        self.latencies, self.first, self.outcomes = Counter(), Counter(), Counter()
        self.fallback_ms, self.fallback_outcomes = Counter(), Counter()
        self.queue_ms, self.waits, self.skips, self.retries = Counter(), Counter(), Counter(), Counter()
        self.thinking = 0
        self.units = self.usage = self.input = self.output = self.cuts = 0

    def add(self, outcome, ms=None, first=None, tokens_in=None, tokens_out=None, n=1):
        self.outcomes[outcome if outcome in REASONS else "other"] += 1
        self.units += n if _numeric(n) else 1
        self.measure(ms, first, tokens_in, tokens_out)

    def measure(self, ms, first, tokens_in, tokens_out):
        # Chat events default to zero for bypasses and uninstrumented requests.
        if _numeric(ms) and ms > 0:
            self.latencies[round(ms)] += 1
        if _numeric(first):
            self.first[round(first)] += 1
        if _numeric(tokens_in) and _numeric(tokens_out):
            self.input += tokens_in
            self.output += tokens_out
            self.usage += 1

    def summary(self, *, routed=False):
        total = sum(self.outcomes.values())
        ok = self.outcomes["success"] if routed else sum(self.outcomes[key] for key in SUCCESS)
        cuts = self.cuts + self.outcomes["truncated"] + self.outcomes["length"] + self.outcomes["thinking_limit"]
        timeouts = sum(self.outcomes[k] for k in TIMEOUT)
        extra = {}
        fallbacks = self.outcomes["fallback"]
        if routed:
            counts = qwen_counts(self.outcomes, self.retries, self.skips)
            attempts, timeouts = counts["attempts"], counts["timeouts"]
            fallback = sum(self.fallback_outcomes.values())
            fallbacks = counts["fallbacks"]
            extra = {
                **counts, "accepted_rate": _rate(ok, attempts),
                "queue": _quantiles(self.queue_ms), "wait_outcomes": dict(self.waits),
                "format_rate": _rate(counts["format_errors"], attempts),
                "timeout_rate": _rate(timeouts, attempts), "thinking": self.thinking,
                "fallback_rate": _rate(fallbacks, total), "fallback_events": fallback,
                "fallback_success": self.fallback_outcomes["success"],
                "fallback_success_rate": _rate(self.fallback_outcomes["success"], fallback),
                "fallback_latency": _quantiles(self.fallback_ms),
                "fallback_reasons": {k: v for k, v in self.fallback_outcomes.items() if k != "success"},
            }
        return {
            "success_rate": _rate(ok, total), "truncation_rate": _rate(cuts, total),
            "events": total, "units": self.units, "success": ok, "ignored": self.outcomes["ignored"] + self.outcomes["quiet_ignored"],
            "quiet_saved": self.outcomes["quiet_saved"],
            **extra, "timeouts": timeouts, "fallbacks": fallbacks,
            "truncated": cuts,
            "latency": _quantiles(self.latencies), "first": _quantiles(self.first),
            "usage": self.usage, "input": self.input if self.usage else None,
            "output": self.output if self.usage else None,
            "reasons": {key: n for key, n in self.outcomes.most_common() if key not in SUCCESS},
        }


def _rate(n, total):
    return round(100*n/total, 1) if total else None


def _rollup(task):
    return "qwen" if task in FOREGROUND else "qwen_background"


def _events(conn, bot, gids, since, now):
    stats = {key: _Stats() for key in ("chat", "compression", "memory_call", "memory_wait", "progress", "recall", "sticker", *ROUTED)}
    expired = blocked = 0
    lifecycle = Counter()
    auto = dict.fromkeys(("judge_skip", "judge_pass", "retry", "cancel", "sent"), 0)
    rows = conn.execute(
        "SELECT kind,outcome,ms,first_ms,input,output,n FROM chat_events WHERE bot=? AND gid>0 "
        "AND gid IN (SELECT value FROM json_each(?)) AND at BETWEEN ? AND ?",
        (bot, packed(gids), since, now),
    )
    for kind, outcome, ms, first, token_in, token_out, n in rows:
        if kind in {"expiry", "capacity", "exhausted", "compression_retry"} and _numeric(n):
            lifecycle[kind, outcome] += n
        if kind == "auto" and outcome in auto:
            auto[outcome] += n if _numeric(n) else 1
        if kind == "sticker_review" and outcome == "blocked" and _numeric(n):
            blocked += n
        if kind == "buffer" and outcome == "expired" and _numeric(n):
            expired += n
        if kind == "truncation" and outcome in stats and _numeric(n):
            stats[outcome].cuts += n
            if outcome in TASK_KEYS:
                stats[_rollup(outcome)].cuts += n
        if kind.startswith(("qwen_wait_", "qwen_skip_", "qwen_retry_")):
            _, event, name = kind.split("_", 2)
            task = "qwen_" + name
            if task in TASK_KEYS:
                for scope in (task, _rollup(task)):
                    item = stats[scope]
                    if event == "wait" and outcome in {"acquired", "timeout", "cancelled", "revoked"}:
                        item.waits[outcome] += 1
                        if _numeric(ms) and ms > 0:
                            item.queue_ms[round(ms)] += 1
                    elif event == "skip":
                        item.skips[outcome if outcome in REASONS else "other"] += 1
                    elif event == "retry":
                        item.retries[outcome if outcome in REASONS else "other"] += 1
                        item.measure(ms, first, token_in, token_out)
            continue
        if kind.startswith(("fallback_", "thinking_")):
            task = "qwen_" + kind.partition("_")[2]
            if task in TASK_KEYS:
                for scope in (task, _rollup(task)):
                    if kind.startswith("thinking_"):
                        stats[scope].thinking += 1
                    else:
                        key = outcome if outcome in REASONS else "other"
                        stats[scope].fallback_outcomes[key] += 1
                        # Every fallback event has explicit elapsed time, including sub-ms results.
                        if _numeric(ms):
                            stats[scope].fallback_ms[round(ms)] += 1
            continue
        if kind not in stats or kind in {"qwen", "qwen_background"}:
            continue
        stats[kind].add(outcome, ms, first, token_in, token_out, n)
        if kind in TASK_KEYS:
            stats[_rollup(kind)].add(outcome, ms, first, token_in, token_out, n)
    auto["judged"] = auto["judge_skip"] + auto["judge_pass"]
    recovered = lifecycle["compression_retry", "recovered"]
    attempts = recovered + lifecycle["compression_retry", "failed"]
    cleanup = sum(n for (kind, _), n in lifecycle.items() if kind == "expiry")
    details = dict(recovered=recovered, retries=attempts, recovery_rate=_rate(recovered, attempts),
                   legacy_expired=expired, expired_unprocessed=lifecycle["expiry", "unprocessed"],
                   extracted=lifecycle["expiry", "extracted"], exhausted=lifecycle["exhausted", "unprocessed"],
                   capacity=lifecycle["capacity", "unprocessed"])
    return stats, expired + cleanup, auto, blocked, details


def _deliveries(conn, bot, gids, since, now):
    # This source has a separate seven-day / 2048-row rotating cap. Never combine its
    # counts with chat_events, which can cover the same turns.
    timings, queue = _Stats(), Counter()
    auto = searches = 0
    scopes = [_scope(bot, gid) for gid in gids]
    for status, payload in conn.execute(
        "SELECT state,metrics FROM chat_deliveries WHERE scope IN (SELECT value FROM json_each(?)) "
        "AND created_at BETWEEN ? AND ?", (packed(scopes), max(since, now-7*DAY), now),
    ):
        try:
            data = json.loads(payload)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(data, dict) or not _numeric(data.get("elapsed_ms")):
            continue
        timings.add(status, data["elapsed_ms"], data.get("first_ms"),
                    data.get("input_tokens"), data.get("output_tokens"))
        if _numeric(data.get("queue_ms")):
            queue[round(data["queue_ms"])] += 1
        auto += int(data.get("auto_reply") is True)
        if _numeric(data.get("group_memory_searches")):
            searches += data["group_memory_searches"]
    return {**timings.summary(), "queue": _quantiles(queue), "auto": auto, "searches": searches}


def _backlog(conn, settings, gids, now):
    bot = settings.bot_qq
    window = settings.group_context_messages
    ttl = min(DAY, settings.group_context_short_ttl_hours*3600)
    result = {"pending": 0, "retry_rows": 0, "retry_batches": 0, "oldest_seconds": None,
              "urgent": 0, "profiles": 0, "window": window}
    params = (bot, packed(gids), now-ttl)
    result.update(unprocessed=0, urgent_unprocessed=0)
    if _has(conn, "group_context_buffer"):
        for size, oldest, urgent in conn.execute(
            "SELECT count(*),min(b.at),sum(b.at<=?) FROM group_context_buffer b "
            "LEFT JOIN group_memory_processing p USING(bot,gid,message_id) WHERE coalesce(p.held,0)=0 "
            "AND b.bot=? AND b.gid IN (SELECT value FROM json_each(?)) AND b.at>=? GROUP BY b.gid HAVING count(*)>?",
            (now-ttl+7200, *params, window),
        ):
            result["pending"] += size-window
            result["urgent"] += min(urgent, size-window)
            result["oldest_seconds"] = max(result["oldest_seconds"] or 0, int(now-oldest))
        if _has(conn, "group_compaction_retry") and _has(conn, "group_quiet_extracted"):
            result["unprocessed"], result["urgent_unprocessed"] = conn.execute(
                """SELECT count(*),coalesce(sum(b.at<=?),0) FROM group_context_buffer b
                LEFT JOIN group_quiet_extracted q USING(bot,gid,message_id)
                LEFT JOIN group_compaction_retry r USING(bot,gid,message_id)
                LEFT JOIN group_memory_processing p USING(bot,gid,message_id)
                WHERE coalesce(p.held,0)=0 AND b.bot=? AND b.gid IN (SELECT value FROM json_each(?)) AND b.at>=?
                  AND b.role='user' AND q.message_id IS NULL AND coalesce(r.reason,'')!='exhausted'""",
                (now-ttl+7200, *params),
            ).fetchone()
        if _has(conn, "group_compaction_retry"):
            result["retry_batches"], result["retry_rows"] = conn.execute(
                "SELECT count(*),coalesce(sum(n),0) FROM (SELECT count(*) AS n FROM group_compaction_retry "
                "JOIN group_context_buffer USING(bot,gid,message_id) WHERE reason!='exhausted' AND bot=? "
                "AND gid IN (SELECT value FROM json_each(?)) AND at>=? GROUP BY gid,chunk)", params,
            ).fetchone()
    if _has(conn, "profile_inbox"):
        result["profiles"] = conn.execute(
            "SELECT count(*) FROM profile_inbox WHERE bot=? AND gid IN (SELECT value FROM json_each(?)) AND at>=?",
            (bot, packed(gids), now-DAY),
        ).fetchone()[0]
    return result


def _feedback(conn, bot, gids, since, now):
    # Pending is the live review queue. The category breakdown is by submission time.
    counts = dict.fromkeys(("pending", "meme", "gpu", "no_name", "not_sticker", "restrained"), 0)
    if _has(conn, "interaction_feedback"):
        counts["pending"] = conn.execute(
            "SELECT count(*) FROM interaction_feedback WHERE bot=? AND gid IN (SELECT value FROM json_each(?)) "
            "AND status='pending'", (bot, packed(gids)),
        ).fetchone()[0]
        for kind, n in conn.execute(
            "SELECT kind,count(*) FROM interaction_feedback WHERE bot=? AND gid IN (SELECT value FROM json_each(?)) "
            "AND at BETWEEN ? AND ? GROUP BY kind", (bot, packed(gids), since, now),
        ):
            if kind in counts and kind != "pending":
                counts[kind] = n
    counts["positive"] = counts["meme"]
    counts["negative"] = counts["restrained"] + counts["not_sticker"] + counts["gpu"] + counts["no_name"]
    return counts


def _index(conn, bot, gids, now):
    total = indexed = 0
    if _has(conn, "group_long_term_memories"):
        active = f"m.bot=? AND m.gid IN (SELECT value FROM json_each(?)) AND {ACTIVE}"
        params = (bot, packed(gids), now, now)
        total = conn.execute("SELECT count(*) FROM group_long_term_memories m WHERE " + active, params).fetchone()[0]
        if _has(conn, "group_memory_vectors"):
            indexed = conn.execute(
                "SELECT count(*) FROM group_long_term_memories m JOIN group_memory_vectors v "
                "ON m.bot=v.bot AND m.gid=v.gid AND m.id=v.memory_id AND m.version=v.version "
                "WHERE v.model=? AND length(v.vector)=? AND " + active, (MODEL, DIM*4, *params),
            ).fetchone()[0]
    return {"indexed": indexed, "active": total, "coverage": _rate(indexed, total)}


def _qwen_live(conn, settings, now, gid, context_setting):
    """Global snapshots only. Keep model credentials, source IDs and text out of analytics."""
    from packages.core.personal_delivery import route
    from packages.core.private_hybrid import configured
    from packages.core.relay_cache import RelayCache
    from packages.core.relay_prescreen_queue import counts
    from packages.platform.read_view import ProjectionPending

    data = state(conn, "hybrid", f"{settings.bot_qq}:runtime", {})
    if not isinstance(data, dict):
        data = {}
    labels = {**TASKS, "relay": "搬运筛选", "relay_probe": "搬运探测", "probe": "连接测试",
              "private": "私人任务", "other": "其他任务"}
    active, waiting, context = data.get("active_tasks"), data.get("waiting"), data.get("context_tokens")
    context = context if _numeric(context) and context else None

    def public_task(key):
        if key.startswith("private_"):
            return "private"
        return key if key in labels else "other"

    counts_waiting = Counter()
    if isinstance(waiting, dict):
        for key, count in waiting.items():
            if _numeric(count):
                counts_waiting[public_task(key)] += count
    result = {
        "active_tasks": [public_task(key) for key in active if isinstance(key, str)]
        if isinstance(active, list) else None,
        "waiting": dict(counts_waiting) if isinstance(waiting, dict) else None,
        "context_tokens": context, "effective_context": min(context_setting, context) if context else None,
        "labels": labels,
    }
    if gid:
        return result
    result["relay"] = None
    if configured(settings) and route(conn, settings):
        cache = RelayCache(settings)
        try:
            if cache.path.exists():
                with cache._projection() as rc:
                    backlog = counts(rc, now, cache.owner)
                    result["relay"] = {k: backlog[k] for k in (
                        "prescreen_pending", "prescreen_waiting", "prescreen_media_failed",
                        "prescreen_model_failed", "prescreen_oldest_seconds", "prescreen_oversized",
                    ) if _numeric(backlog.get(k))}
                    if not backlog.get("prescreen_pending"):
                        result["relay"].pop("prescreen_oldest_seconds", None)
        except (OSError, sqlite3.Error, ProjectionPending):
            pass  # An unavailable relay cache must not disable group diagnostics.
    return result


def dashboard(settings, db, gid, days, scope, *, now=None):
    now = time.time() if now is None else now
    with closing(db.connect()) as conn:
        conn.execute("BEGIN")
        groups = _groups(conn, settings, gid)
        if scope == "group":
            groups = [gid]
        bot = settings.bot_qq
        stats, expired, auto, blocked, lifecycle = _events(conn, bot, groups, now-days*DAY, now)
        delivery = _deliveries(conn, bot, groups, now-days*DAY, now)
        config = _settings(conn, bot, gid)
        return {
            "group_id": str(gid), "scope": scope, "days": days, "groups": len(groups),
            "start": now-days*DAY, "end": now, "auto": auto, "sticker_blocked": blocked,
            "feedback": _feedback(conn, bot, groups, now-days*DAY, now),
            "index": _index(conn, bot, groups, now),
            "settings": config, "expired": expired, "lifecycle": lifecycle, "delivery": delivery,
            "stats": {k: v.summary(routed=k in ROUTED) for k, v in stats.items()},
            "qwen_live": _qwen_live(conn, settings, now, gid, config["values"]["context"]),
            "memory": memory_diagnostics.report(conn, bot, groups, now, days, scope == "group"),
            "tasks": TASK_KEYS, "task_rollups": {k: _rollup(k) for k in TASK_KEYS},
            "backlog": _backlog(conn, settings, groups, now),
        }


def install(app, settings, db, authenticated):
    db.execute_script(chat_runtime.SCHEMA)
    access = [Depends(authenticated)]
    main = "/api/workspace/runtime"
    group = "/api/workspace/groups/{gid}/runtime"

    def group_id(gid):
        try:
            return number(gid)
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get(main + "/usage", dependencies=access)
    def feature_usage(days: int = 7):
        from packages.core.admin_catalog import INDEX
        from packages.core.admin_management import FEATURES
        from packages.platform import usage

        if days not in (7, 30):
            raise HTTPException(422, "只支持 7 或 30 天。")
        data = usage.summary(db, days)
        for item in data["items"]:
            name = item["name"]
            if item["kind"] == "plugin" and name in FEATURES:
                item["label"] = FEATURES[name]
            elif item["kind"] == "admin" and name in INDEX:
                item["label"] = INDEX[name]["label"]
        return data

    @app.get(main, dependencies=access)
    def all_runtime(days: int = 1):
        if days not in (1, 7, 30):
            raise HTTPException(422, "只支持 1、7 或 30 天。")
        return dashboard(settings, db, 0, days, "all")

    @app.get(group, dependencies=access)
    def group_runtime(gid: str, days: int = 1, scope: Literal["group", "all"] = "group"):
        if days not in (1, 7, 30):
            raise HTTPException(422, "只支持 1、7 或 30 天。")
        return dashboard(settings, db, group_id(gid), days, scope)

    @app.post(main, dependencies=access)
    def change_defaults(body: _Changes):
        return _update(db, settings, 0, body.changes)

    @app.post(group + "/memory-retry", dependencies=access)
    def retry_candidate(gid: str, body: memory_diagnostics.Retry):
        target = group_id(gid)
        with db.transaction() as conn:
            _groups(conn, settings, target)
            return memory_diagnostics.expedite(conn, settings.bot_qq, target, body.ticket, time.time())

    @app.post(group, dependencies=access)
    def change_group(gid: str, body: _Changes):
        return _update(db, settings, group_id(gid), body.changes)
