"""Owner-scoped, read-only rollout measurements. Never return payloads or identifiers."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from contextlib import closing

from packages.core.gpt_recovery import KINDS
from packages.core.profile_memory import state

DAY = 86400
WEEK = 7 * DAY
BJ = 8 * 3600
AUX = ("judge", "sticker", "url")
KEYS = (*AUX, "gpt", "qq", "agent")

# Same denominators as the runtime page. No synthetic probes are written to chat_events.
BYPASS = {"busy", "paused", "privacy", "input_limit", "blocked", "unconfigured", "foreground",
          "queue_timeout", "prepare_error", "stale", "skipped"}
TIMEOUT = {"timeout", "connect_timeout", "first_timeout", "generation_timeout"}
FORMAT = {"invalid", "candidate", "bad_shape", "invalid_json", "invalid_response", "empty"}
QWEN = BYPASS | TIMEOUT | FORMAT | {
    "success", "connect_failed", "network", "server", "rate_limit", "auth", "model", "http",
    "unsafe_output", "truncated", "thinking_limit", "incomplete_stream",
    "context_limit", "request_too_large", "bad_request",
}
KINDS_BY_KEY = {
    **{"qwen_" + task: QWEN for task in AUX},
    **{"qwen_retry_" + task: QWEN for task in AUX},
    **{"qwen_skip_" + task: {"timeout"} for task in AUX},
    **{"fallback_" + task: {"success", "failed", "empty", "timeout", "cancelled", "revoked"} for task in AUX},
    "gpt": KINDS | {"ok"},
    "qq": {"generated", "failed", "sent", "uncertain"},
    "agent": {"", "source", "service", "timeout", "invalid", "budget", "run_limit"},
}


def _rate(count, total):
    return round(100 * count / total, 2) if total else None


def qwen_counts(outcomes, retries, skips):
    """One final result per eligible task. Retries are calls, skip markers are neither."""
    eligible = outcomes.total()
    bypassed = sum(outcomes[k] for k in BYPASS)
    skipped = skips + Counter({k: outcomes[k] for k in ("stale", "skipped")})
    # Older releases recorded only the final Qwen result, without a fallback receipt.
    return {
        "eligible": eligible, "bypassed": bypassed,
        "attempts": eligible - bypassed + retries.total(),
        "retries": retries.total(), "retry_reasons": dict(retries),
        "skipped": skipped.total(), "skip_reasons": dict(skipped),
        "fallbacks": max(0, eligible - outcomes["success"] - skipped.total()),
        "format_errors": sum(outcomes[k] + retries[k] for k in FORMAT),
        "timeouts": sum(outcomes[k] + retries[k] for k in TIMEOUT),
    }


def _summary(rows, key, legacy=False):
    data = rows.get("qwen_" + key if key in AUX else key, Counter())
    success = {"agent": "", "gpt": "ok", "qq": "sent"}.get(key, "success")
    ok = data[success]
    total = data.total()
    extra = {}
    if key in AUX:
        counts = qwen_counts(data, rows.get("qwen_retry_" + key, Counter()),
                             rows.get("qwen_skip_" + key, Counter()))
        attempts = counts["attempts"]
        fallback = rows.get("fallback_" + key, Counter())
        errors = counts["format_errors"]
        extra = {
            **counts, "completion_rate": _rate(ok, total),
            "format_errors": errors if not legacy else None,
            "format_rate": _rate(errors, attempts) if not legacy else None,
            "timeout_rate": _rate(counts["timeouts"], attempts),
            "fallback_events": fallback.total(), "fallback_success": fallback["success"],
            "fallback_rate": _rate(counts["fallbacks"], total),
            "fallback_success_rate": _rate(fallback["success"], fallback.total()),
            "fallback_gap": fallback.total() != counts["fallbacks"],
        }
        total = attempts
    return {
        "total": total, "success": ok, "rate": _rate(ok, total),
        "reasons": {k: n for k, n in data.most_common() if k != success}, **extra,
    }


def _accept(summary):
    # Use integer comparisons to avoid accepting a rate rounded to a threshold.
    n = summary["total"]
    checks = {
        "success": summary["success"] * 100 >= 90 * n,
        "format": summary["format_errors"] * 100 < 3 * n,
        "timeout": summary["timeouts"] * 100 < 5 * n,
    }
    status = "pending" if n < 100 else "pass" if all(checks.values()) else "fail"
    return {**summary, "status": status, "checks": checks if n >= 100 else None}


def _rows(c, s, gids, tables, start, end):
    bot, owner = s.bot_qq, s.owner_qq
    if "chat_events" in tables and gids:
        yield from c.execute(
            "SELECT at,kind,outcome FROM chat_events WHERE bot=? AND at>=? AND at<? "
            "AND gid IN (SELECT value FROM json_each(?)) AND kind IN (SELECT value FROM json_each(?))",
            (bot, start, end, json.dumps(gids), json.dumps([k for k in KINDS_BY_KEY if "_" in k])),
        )
    if "agent_outcomes" in tables:
        yield from c.execute(
            "SELECT at,'agent',reason FROM agent_outcomes WHERE bot=? AND owner=? AND at>=? AND at<?",
            (bot, owner, start, end),
        )
    if "chat_deliveries" in tables:
        scopes = [f"{bot}:group:{gid}" for gid in gids] + [f"{bot}:private:{owner}"]
        yield from c.execute(
            "SELECT created_at,'qq',state FROM chat_deliveries WHERE created_at>=? AND created_at<? "
            "AND scope IN (SELECT value FROM json_each(?))", (start, end, json.dumps(scopes)),
        )
    if "gpt_transport" in tables:
        yield from c.execute(
            "SELECT at,'gpt',outcome FROM gpt_transport WHERE bot=? AND owner=? AND at>=? AND at<?",
            (bot, owner, start, end),
        )


def dashboard(settings, db, *, now=None):
    """Return only aggregate counts and rates, using one consistent SQLite snapshot."""
    now = time.time() if now is None else now
    today = ((now + BJ) // DAY) * DAY - BJ
    buckets = defaultdict(lambda: defaultdict(Counter))
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        active = state(c, "personal_delivery", "active")
        if active is not None and (not isinstance(active, dict) or
                (active.get("bot"), active.get("owner")) != (settings.bot_qq, settings.owner_qq)):
            return {}
        raw = state(c, "access", "groups", settings.group_ids)
        gids = [gid for gid in raw if type(gid) is int and gid > 0] if isinstance(raw, list) else []
        release = state(c, "quality_rollout", "v47", {})
        if not isinstance(release, dict):
            release = {}
        started = release.get("started")
        if type(started) not in (float, int) or not 0 < started <= now:
            started = None
        version = release.get("version")
        if not isinstance(version, str) or not re.fullmatch(r"v?4\.7(?:\.\d{1,3})?", version):
            version = None
        # Keep equal pre-/post-release durations and independent rolling windows.
        span = min(now - started, WEEK) if started else 0
        since = max(started, now - 30 * DAY) if started else now
        earliest = max(now - 30 * DAY, min(now - WEEK, started - span if started else now))
        for at, kind, outcome in _rows(c, settings, gids, tables, earliest, now):
            reason = outcome if outcome in KINDS_BY_KEY[kind] else "other"
            if at >= now - WEEK:
                buckets["week"][kind][reason] += 1
            if at >= today - 6 * DAY:
                day_index = -int((at - today) // DAY)
                buckets[("day", day_index)][kind][reason] += 1
            if at >= now - DAY:
                buckets["day"][kind][reason] += 1
                buckets[("hour", int((at - (now - DAY)) // (4 * 3600)))][kind][reason] += 1
            if started and started - span <= at < started + span:
                buckets["before" if at < started else "after"][kind][reason] += 1
            if at >= since:
                buckets["rollout"][kind][reason] += 1

    def window(label, start, end, *, compact=False):
        legacy = not started or start < started
        result = {"start": start, "end": end, "legacy": legacy}
        for key in KEYS:
            summary = _summary(buckets[label], key, legacy)
            if compact:
                summary = {k: summary[k] for k in ("rate", "total", "success")}
            result[key] = summary
        return result

    windows = {"day": window("day", now - DAY, now), "week": window("week", now - WEEK, now)}
    acceptance = {
        "since": since if started else None,
        "day_elapsed": bool(started and now - started >= DAY),
        "week_elapsed": bool(started and now - started >= WEEK),
        **{k: _accept(_summary(buckets["rollout"], k)) for k in ("judge", "sticker")},
    }
    return {
        "at": now, "started": started, "version": version, "windows": windows,
        "acceptance": acceptance, "gpt_available": "gpt_transport" in tables,
        "days": [window(("day", i), today - i * DAY, min(today + (1-i)*DAY, now), compact=True)
                 for i in range(6, -1, -1)],
        "hours": [window(("hour", i), now - DAY + i*14400, now - DAY + (i+1)*14400, compact=True)
                  for i in range(6)],
        "before": window("before", started - span, started) if span else None,
        "after": window("after", started, started + span) if span else None,
        "comparison_expired": bool(span and started - span < now - 30*DAY),
        "delivery_gap": bool(span and started - span < now - WEEK),
    }
