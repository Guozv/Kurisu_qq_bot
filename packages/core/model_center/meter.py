"""Qoder admission and separate content-free telemetry for actual model calls.

Reservations limit dispatches across all bots sharing the database. They are
neither evidence of a completed call nor a measure of billed account credits.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .catalog import NAMES
from .qoder import QoderError, valid_model_id
from .tasks import TASKS

_HOUR = 3600
_DAY = 24 * _HOUR
_BEIJING = 8 * _HOUR
_LEASE = 200  # Gateway deadline is 180 s. A dead worker cannot hold a slot indefinitely.
_QODER = "qoder_cn"


def _day(now):
    return (now + _BEIJING) // _DAY * _DAY - _BEIJING


def qoder_counts(conn, *, now=None) -> dict[str, int]:
    """Count even unconfirmed dispatches for quota. Active slots span Beijing midnight."""
    now = time.time() if now is None else now
    start = _day(now)
    daily, hourly, active = conn.execute(
        """SELECT count(*) FILTER (WHERE started >= ?),
                  count(*) FILTER (WHERE started >= ?),
                  count(*) FILTER (WHERE active_until > ?)
           FROM model_reservations WHERE provider=? AND started BETWEEN ? AND ?""",
        (start, now // _HOUR * _HOUR, now, _QODER, start - _LEASE, now),
    ).fetchone()
    return {"daily": daily, "hourly": hourly, "active": active}


def _blocked(conn, bot, now):
    row = conn.execute(
        "SELECT value FROM state WHERE namespace='model_limits' AND key=?", (str(bot),)
    ).fetchone()
    try:
        limits = json.loads(row[0]) if row else {}
    except (TypeError, ValueError, RecursionError):
        limits = {}
    if not isinstance(limits, dict) or any(
        type(limits.get(k)) is not int or limits[k] <= 0 for k in ("daily", "hourly")
    ):
        return "qoder_disabled"
    counts = qoder_counts(conn, now=now)
    if counts["daily"] >= limits["daily"]:
        return "qoder_daily_limit"
    if counts["hourly"] >= limits["hourly"]:
        return "qoder_hourly_limit"
    if counts["active"] >= 2:
        return "qoder_busy"
    return None


def reserve_qoder(db, bot, *, now=None) -> str:
    """Use the same BEGIN IMMEDIATE for reading live limits, counting and claiming."""
    try:
        with db.transaction() as conn:
            now = time.time() if now is None else now
            conn.execute(
                "DELETE FROM model_reservations WHERE provider=? AND started<? AND active_until<=?",
                (_QODER, _day(now), now),
            )
            reason = _blocked(conn, bot, now)
            if not reason:
                token = secrets.token_hex(16)
                conn.execute(
                    "INSERT INTO model_reservations(id,provider,started,active_until) VALUES(?,?,?,?)",
                    (token, _QODER, now, now + _LEASE),
                )
    except sqlite3.Error:
        raise QoderError("qoder_unavailable") from None
    if reason:
        raise QoderError(reason)
    return token


def finish_qoder(db, token, *, sent=True, now=None):
    """Refund only an explicitly unsent live lease. A settled or expired lease stays charged."""
    try:
        with db.transaction() as conn:
            now = time.time() if now is None else now
            if sent is False:
                conn.execute(
                    "DELETE FROM model_reservations WHERE id=? AND provider=? AND active_until>?",
                    (token, _QODER, now),
                )
            else:
                conn.execute(
                    "UPDATE model_reservations SET active_until=0 WHERE id=? AND provider=?",
                    (token, _QODER),
                )
    except sqlite3.Error:
        # If settlement fails, leave the claim charged until reset and let the lease expire.
        # Propagating the error could trigger a second provider call after dispatch.
        return


_SCOPE = re.compile(r"global|private|(?:group|source):[0-9]{1,19}|rule:[A-Za-z0-9_-]{1,64}")
# Only transport / admission codes. Never persist exception text or response bodies.
_OUTCOMES = frozenset(
    """
    ok error failed timeout cancelled blocked busy rate_limit fallback
    connection_error connect_timeout connect_failed first_timeout generation_timeout
    network auth auth_error provider server upstream_error bad_request http not_found
    empty_response incomplete_stream invalid_response invalid_json invalid invalid_model
    invalid_message invalid_request invalid_image invalid_tool invalid_tool_call tool_call_missing
    request_too_large response_too_large context_limit input_limit image_limit thinking_limit
    queue_timeout truncated empty bad_shape privacy revoked paused unconfigured not_configured
    qoder_daily_limit qoder_hourly_limit qoder_busy qoder_disabled qoder_unavailable
""".split()
)


def safe_model(model):
    if not valid_model_id(model) or model.lower().startswith(("sk-", "ghp_", "github_pat_", "xoxb-")):
        return ""
    return model


def _number(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def _milliseconds(value):
    return round(value) if type(value) in (int, float) and 0 <= value < 2**53 else None


def _has_attempt_flags(conn):
    return (
        conn.execute(
            "SELECT count(*) FROM pragma_table_info('model_calls') WHERE name IN ('retry','switched')"
        ).fetchone()[0]
        == 2
    )


def record(
    db,
    bot,
    *,
    task,
    scope,
    provider,
    model,
    outcome,
    elapsed_ms,
    first_ms=None,
    input_tokens=None,
    output_tokens=None,
    fallback=False,
    retry=None,
    switched=None,
    revision=0,
    now=None,
):
    """Best effort. The caller supplies registry IDs, never an exception, prompt or response."""
    try:
        bot = int(bot)
        now = time.time() if now is None else now
        elapsed = _milliseconds(elapsed_ms)
        if task not in TASKS or not _SCOPE.fullmatch(scope) or elapsed is None:
            return
        if provider not in NAMES:
            provider = "unknown"
        model = safe_model(model)
        if outcome == "success":
            outcome = "ok"
        elif not isinstance(outcome, str) or outcome not in _OUTCOMES:
            outcome = "error"
        with db.transaction() as conn:
            values = (
                bot,
                now,
                task,
                scope,
                provider,
                model,
                outcome,
                int(fallback is True),
                elapsed,
                _milliseconds(first_ms),
                _number(input_tokens),
                _number(output_tokens),
                _number(revision) or 0,
            )
            columns = (
                "bot,at,task,scope,provider,model,outcome,fallback,elapsed_ms,first_ms,input,output,revision"
            )
            # Old workers may not report these flags. Missing observations stay NULL.
            if (retry is not None or switched is not None) and _has_attempt_flags(conn):
                columns += ",retry,switched"
                values += tuple(int(v) if type(v) is bool else None for v in (retry, switched))
            placeholders = ",".join("?" * len(values))
            conn.execute(f"INSERT INTO model_calls({columns}) VALUES({placeholders})", values)
            conn.execute("DELETE FROM model_calls WHERE bot=? AND at<?", (bot, _day(now) - 29 * _DAY))
    except Exception:
        # Diagnostics must not trigger retries or log sensitive exception details.
        return


def _percentiles(samples):
    if not samples:
        return None, None
    samples.sort()
    # Nearest rank, as in the auxiliary-model metrics. Omitted first-token times stay unknown.
    return samples[(len(samples) - 1) // 2], samples[(95 * len(samples) - 1) // 100]


@dataclass
class _Stats:
    elapsed: list[int] = field(default_factory=list)
    first: list[int] = field(default_factory=list)
    failures: int = 0
    fallbacks: int = 0
    inputs: int | None = None
    outputs: int | None = None

    retries: int | None = None
    switches: int | None = None
    errors: Counter = field(default_factory=Counter)

    def add(self, outcome, fallback, elapsed, first, inputs, outputs, retry, switched):
        self.elapsed.append(elapsed)
        if first is not None:
            self.first.append(first)
        if outcome != "ok":
            self.failures += 1
            self.errors[outcome if outcome in _OUTCOMES else "error"] += 1
        if retry in (0, 1):
            self.retries = (self.retries or 0) + retry
        if switched in (0, 1):
            self.switches = (self.switches or 0) + switched
        self.fallbacks += fallback
        if inputs is not None:
            self.inputs = (self.inputs or 0) + inputs
        if outputs is not None:
            self.outputs = (self.outputs or 0) + outputs

    def summary(self, *, diagnostics=False):
        p50, p95 = _percentiles(self.elapsed)
        first_p50, first_p95 = _percentiles(self.first)
        result = dict(
            calls=len(self.elapsed),
            failures=self.failures,
            fallbacks=self.fallbacks,
            input=self.inputs,
            output=self.outputs,
            p50_ms=p50,
            p95_ms=p95,
            first_p50_ms=first_p50,
            first_ms=first_p95,
        )
        if diagnostics:
            result.update(errors=dict(self.errors), retries=self.retries, switches=self.switches)
        return result


def usage(conn, bot, scope, days, *, now=None, allowed_scopes=None) -> dict:
    """Keep the original task projection stable while using the same accounting as the report."""
    return report(conn, bot, scope, days, now=now, allowed_scopes=allowed_scopes, diagnostics=False)["tasks"]


def report(
    conn, bot, scope, days, *, now=None, allowed_scopes=None, task="", provider="", model="", diagnostics=True
):
    """Summarize observed attempts, not nominal routes, for Beijing calendar days including today."""
    if type(days) is not int or days not in (1, 7, 30):
        raise ValueError("invalid_days")
    now = time.time() if now is None else now
    start = _day(now) - (days - 1) * _DAY
    tasks = defaultdict(_Stats)
    providers = defaultdict(lambda: defaultdict(_Stats))
    breakdown = defaultdict(_Stats)
    total = _Stats()
    models = set()
    flags = "retry,switched" if diagnostics and _has_attempt_flags(conn) else "NULL,NULL"
    rows = conn.execute(
        f"""SELECT scope,task,provider,model,outcome,fallback,elapsed_ms,first_ms,input,output,{flags}
            FROM model_calls WHERE bot=? AND at BETWEEN ? AND ? AND (?='global' OR scope=?)
            AND (?='' OR task=?) AND (?='' OR provider=?)""",
        (bot, start, now, scope, scope, task, task, provider, provider),
    )
    for audience, key, source, slug, *metrics in rows:
        if key not in TASKS or (allowed_scopes is not None and audience not in allowed_scopes):
            continue
        if source not in NAMES:
            source = "unknown"
        slug = safe_model(slug)
        if slug:
            models.add(slug)
        if model and slug != model:
            continue
        tasks[key].add(*metrics)
        providers[key][source, slug].add(*metrics)
        if diagnostics:
            total.add(*metrics)
            breakdown[source, slug].add(*metrics)

    def by_model(groups):
        return [
            dict(provider=k, model=m, **values.summary(diagnostics=diagnostics))
            for (k, m), values in sorted(groups.items())
        ]

    result = {
        key: dict(values.summary(diagnostics=diagnostics), providers=by_model(providers[key]))
        for key, values in tasks.items()
    }
    return dict(
        tasks=result,
        models=sorted(models),
        total=total.summary(diagnostics=diagnostics),
        breakdown=by_model(breakdown),
    )
