"""Content-free measurements, per-turn deadlines and daily background reservations."""

from __future__ import annotations

import asyncio
import time
import secrets
import json
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.llm_errors import LLMUnavailable
from packages.core import gpt_recovery
from packages.platform import timings

MAX_REQUESTS = 12
FOREGROUND = ContextVar("agent_foreground_budget", default=None)
ZONE = ZoneInfo("Asia/Shanghai")
RUN = ContextVar("agent_run", default=None)
GUARD = ContextVar("agent_request_guard", default=None)
TRACE = ContextVar("agent_trace", default=None)
PREVIEW = ContextVar("agent_preview", default=False)
SQL = """
CREATE TABLE IF NOT EXISTS agent_samples(
 bot INTEGER, owner INTEGER, at REAL, turn TEXT, source TEXT, stage TEXT,
 ms REAL, first_ms REAL, input_tokens INTEGER, output_tokens INTEGER, outcome TEXT
);
CREATE INDEX IF NOT EXISTS agent_samples_date ON agent_samples(bot,owner,at);
CREATE INDEX IF NOT EXISTS agent_samples_stage ON agent_samples(bot,owner,stage,at);
CREATE UNIQUE INDEX IF NOT EXISTS agent_gpt_terminal ON agent_samples(bot,owner,source,turn)
 WHERE stage='gpt_request';
CREATE TABLE IF NOT EXISTS agent_foreground(
 bot INTEGER, owner INTEGER, at REAL, requests INTEGER, steps TEXT);
CREATE INDEX IF NOT EXISTS agent_foreground_date ON agent_foreground(bot,owner,at);
CREATE TABLE IF NOT EXISTS agent_run_usage(
 bot INTEGER, owner INTEGER, job TEXT, run INTEGER, requests INTEGER NOT NULL,
 PRIMARY KEY(bot,owner,job));
CREATE TABLE IF NOT EXISTS agent_usage(
 bot INTEGER,owner INTEGER,day TEXT,requests INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(bot,owner,day));
"""
SOURCES = frozenset({"agent", "briefing", "mail", "monitor", "maintenance", "direct", "auto", "runtime"})
_REPORT_SOURCES = SOURCES | {"private"}
STAGES = {
    "turn",
    "gpt",
    "qwen",
    "deepseek",
    "gpt_attempt",
    "gpt_call",
    "gpt_tcp",
    "gpt_tls",
    "connect_retry",
    "tool",
    "send",
    "judge",
    "prepare",
    *timings.STAGES,
    "index",
    "recall",
    "query",
    "rank",
    "encode",
    "route",
    "queue",
    "event_loop",
    "memory",
    "task",
    "fetch",
    "planner",
    "process",
    "context",
}


class _Samples(list):
    """One track. The final GPT outcome must not depend on QQ send success."""

    def __init__(self):
        super().__init__()
        self.recovery = gpt_recovery.CURRENT.get()
        self.job_key = None
        self.requests = 0

    def terminal(self, bot, owner, source, tid):
        if self.recovery:
            if self.recovery.deferred:
                return
            tid = self.recovery.key
            if not self.job_key:
                source = "private"
            else:
                tid = self.job_key
        elif self.job_key:
            tid = self.job_key
        calls = [r for r in self if r[1] == "gpt_call"]
        if not calls:
            calls = [r for r in self if r[1] == "gpt" and r[-1] != "fallback"]
        if not calls or calls[-1][-1] in ("cancelled", "fallback"):
            return
        last = calls[-1]
        err = last[-1]
        outcome = "ok" if err in ("success", "ok") else err if err in gpt_recovery.KINDS else "provider"
        return (
            """INSERT INTO agent_samples(bot,owner,at,turn,source,stage,ms,first_ms,outcome)
            VALUES(?,?,?,?,?,'gpt_request',?,?,?)
            ON CONFLICT(bot,owner,source,turn) WHERE stage='gpt_request'
            DO UPDATE SET at=excluded.at,ms=excluded.ms,first_ms=excluded.first_ms,outcome=excluded.outcome
            WHERE agent_samples.outcome!='ok' AND excluded.outcome='ok'""",
            [(bot, owner, last[0], tid, source, sum(r[2] or 0 for r in calls), last[3], outcome)],
        )


class BudgetExceeded(LLMUnavailable):
    pass


class RunLimitExceeded(BudgetExceeded):
    """Per-execution allowance, persists across pauses and restarts."""


def measure(
    kind, elapsed_ms, *, first_ms=None, input_tokens=None, output_tokens=None, outcome="ok", **ignored
):
    ctx = TRACE.get()
    if ctx and kind in STAGES:

        def metric(value):
            return value if type(value) in (int, float) and 0 <= value <= 1e10 else None

        stamp = time.time()
        ms = metric(elapsed_ms)
        if (
            kind in timings.STAGES
            and ms is not None
            and ms < timings.SLOW_MS
            and outcome in ("ok", "success")
            and first_ms is input_tokens is output_tokens is None
        ):
            try:
                ctx[0].timings.record(stamp, ctx[1], kind, ms)
            except Exception:
                pass
            return
        if kind == "gpt_call" and (job := RUN.get()) and "id" in job and "run" in job:
            ctx[3].job_key = gpt_recovery.request_key(f"job:{job['id']}:{job['run']}")
        ctx[3].append(
            (
                stamp,
                kind,
                ms,
                metric(first_ms),
                metric(input_tokens),
                metric(output_tokens),
                outcome
                if outcome in {"ok", "timeout", "failed", "cancelled", "error", "success", "fallback"}
                or (kind == "gpt_call" and outcome in gpt_recovery.KINDS)
                else "other",
            )
        )


@contextmanager
def span(kind):
    if TRACE.get() is None:
        yield
        return
    start = time.monotonic()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "failed"
        raise
    finally:
        measure(kind, 1000 * (time.monotonic() - start), outcome=outcome)


def today():
    return datetime.now(ZONE).date().isoformat()


def run_limit(config, team=None):
    """Legacy zero/unbounded configurations still respect the hard ceiling."""
    return min(MAX_REQUESTS, config.get("per_run") or MAX_REQUESTS, (team or {}).get("limit", MAX_REQUESTS))


@dataclass
class _ForegroundBudget:
    used: int = 0
    closed: bool = False
    steps: list = field(default_factory=list)
    metrics: Metrics | None = None

    @property
    def remaining(self):
        return MAX_REQUESTS - self.used


@contextmanager
def foreground_budget():
    # Nested tools and asyncio tasks share the object, including provider retries.
    current = FOREGROUND.get()
    if current is not None:
        yield current
        return
    ctx = TRACE.get()
    budget = _ForegroundBudget(metrics=ctx[0] if ctx else None)
    token = FOREGROUND.set(budget)
    try:
        yield budget
    finally:
        budget.closed = True
        FOREGROUND.reset(token)
        if budget.metrics and (budget.used or budget.steps):
            budget.metrics.record_foreground(budget)


_TOOL_STATUS = {
    "ok",
    "failed",
    "error",
    "blocked",
    "denied",
    "timeout",
    "cancelled",
    "skipped",
    "invalid",
    "pending",
}
_CONTROL_TOOLS = {"discover_tools", "request_deep_reasoning", "read_private_context", "final_answer"}


def record_tool(app, req, name, seq, elapsed_ms, status):
    """Store only enumerated operations and bounded numeric measurements."""
    from packages.core.private_hybrid import owner

    budget = FOREGROUND.get()
    if not budget or budget.closed or not owner(app.settings, req) or len(budget.steps) >= 64:
        return
    if type(seq) is not int or not 0 <= seq <= 64 or type(elapsed_ms) not in (float, int):
        return
    if not 0 <= elapsed_ms <= 3600000:
        return
    if type(name) is not str or type(status) is not str:
        return
    if name not in _CONTROL_TOOLS:
        from packages.core.agent_registry import tools

        if name not in {tool.name for tool in tools()}:
            name = "unknown"
    budget.metrics = app.metrics
    budget.steps.append(
        dict(name=name, seq=seq, ms=round(elapsed_ms), status=status if status in _TOOL_STATUS else "other")
    )


# Per-interactive document turn. Count provider retries as well as model tool rounds.
DOCUMENT_ATTEMPTS = ContextVar("document_attempts", default=None)


async def before_gpt():
    guard = GUARD.get()
    if guard and not guard():
        from packages.core.agent_store import Stale

        raise Stale
    counter = DOCUMENT_ATTEMPTS.get()
    if counter is not None and counter[0] >= counter[1]:
        raise RunLimitExceeded("文件任务已达到请求次数上限。")
    budget = FOREGROUND.get()
    if budget is not None:
        if budget.closed or not budget.remaining:
            raise RunLimitExceeded("本条消息已达到请求次数上限。")
        budget.used += 1
    if counter is not None:
        counter[0] += 1
    ctx = TRACE.get()
    if ctx is None:
        return
    service, source, _, _ = ctx
    if source in {"agent", "briefing", "mail", "monitor", "maintenance"}:
        # Goal calls reserve before entering the provider client. Only the first
        # attempt can use that reservation. Provider fallbacks are billed anew.
        job = RUN.get()
        if not (job and job.get("kind") == "goal" and job.pop("_prepaid", False)):
            await asyncio.to_thread(service.reserve)
        if guard and not guard():
            from packages.core.agent_store import Stale

            raise Stale
    measure("gpt_attempt", 0)


class Metrics:
    def __init__(self, settings, db):
        self.db = db
        self.bot = settings.bot_qq
        self.owner = settings.owner_qq
        self.key = f"{self.bot}:{self.owner}"
        db.execute_script(SQL)
        self.timings = timings.Buffer(db, self.bot, self.owner)
        self.foreground = 0
        self.bg_slots = asyncio.Semaphore(2)

    @contextmanager
    def track(self, source):
        assert source in SOURCES
        tid = secrets.token_hex(10)
        samples = _Samples()
        token = TRACE.set((self, source, tid, samples))
        priority = source == "direct"
        self.foreground += int(priority)
        try:
            yield
        except asyncio.CancelledError:
            if samples.recovery:
                samples.recovery.defer()
            raise
        finally:
            self.foreground -= int(priority)
            TRACE.reset(token)
            if samples:
                try:
                    rows = [(self.bot, self.owner, stamp, tid, source, *values) for stamp, *values in samples]
                    statements = [("INSERT INTO agent_samples VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)]
                    if terminal := samples.terminal(self.bot, self.owner, source, tid):
                        statements.append(terminal)
                    self.timings.write(*statements)
                except Exception:
                    pass

    def record_foreground(self, budget):
        try:
            now = time.time()
            steps = json.dumps(sorted(budget.steps, key=lambda s: s["seq"]))
            self.timings.write(
                (
                    "INSERT INTO agent_foreground VALUES(?,?,?,?,?)",
                    [(self.bot, self.owner, now, budget.used, steps)],
                ),
                (
                    "DELETE FROM agent_foreground WHERE bot=? AND owner=? AND at<?",
                    [(self.bot, self.owner, now - 30 * 86400)],
                ),
            )
        except Exception:
            # Diagnostics must never affect delivery.
            pass

    def reserve(self):
        day = today()
        with self.db.transaction() as c:
            row = c.execute(
                "SELECT value FROM state WHERE namespace='agent_limits' AND key=?", (self.key,)
            ).fetchone()
            config = json.loads(row[0]) if row else {}
            limit = config.get("limit", 0)
            job = RUN.get()
            # A preview or maintenance pass has no durable lease. Serialize
            # its counter with daily reservations, including parallel calls.
            samples = TRACE.get()[3] if not job and TRACE.get() else None
            if samples is not None and samples.requests >= run_limit(config):
                raise RunLimitExceeded
            if job:
                from packages.core.agent_store import Stale

                args = (self.bot, self.owner, job["id"], job["run"], job["version"], job["lease"])
                if job.get("kind") == "goal":
                    # The mirrored goal job is deliberately inert in the legacy queue.
                    valid = c.execute(
                        """SELECT 1 FROM agent_jobs j JOIN agent_goals g ON j.id=g.id
                        JOIN agent_goal_runs r ON r.goal=g.id AND r.run=g.run
                        WHERE j.bot=? AND j.owner=? AND j.id=? AND j.run=? AND j.version=? AND j.lease=?
                        AND j.kind='goal' AND j.state='goal' AND g.state='running' AND g.lease=j.lease
                        AND g.epoch=? AND g.version=j.version AND g.run=j.run AND r.inflight=1""",
                        (*args, job["epoch"]),
                    ).fetchone()
                else:
                    valid = c.execute(
                        """SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND run=?
                        AND version=? AND lease=? AND state='running'""",
                        args,
                    ).fetchone()
                if not valid:
                    raise Stale
                count = c.execute(
                    "SELECT requests FROM agent_run_usage WHERE bot=? AND owner=? AND job=? AND run=?",
                    (self.bot, self.owner, job["id"], job["run"]),
                ).fetchone()
                used = count[0] if count else 0
                cap = run_limit(config)
                if job.get("research_cap") and job.get("kind") != "goal":
                    policy_row = c.execute(
                        "SELECT value FROM state WHERE namespace='agent_team' AND key=?", (self.key,)
                    ).fetchone()
                    policy = json.loads(policy_row[0]) if policy_row else {}
                    if job.get("team_active") and not policy.get("enabled", True):
                        raise Stale
                    cap = min(job["research_cap"], run_limit(config, policy))
                if used >= cap:
                    raise RunLimitExceeded
                c.execute(
                    "INSERT OR REPLACE INTO agent_run_usage VALUES(?,?,?,?,?)",
                    (self.bot, self.owner, job["id"], job["run"], used + 1),
                )
            c.execute("INSERT OR IGNORE INTO agent_usage VALUES(?,?,?,0)", (self.bot, self.owner, day))
            if not c.execute(
                "UPDATE agent_usage SET requests=requests+1 WHERE bot=? AND owner=? AND day=? AND (?=0 OR requests<?)",
                (self.bot, self.owner, day, limit, limit),
            ).rowcount:
                raise BudgetExceeded
            if samples is not None:
                samples.requests += 1
            n = c.execute(
                "SELECT requests FROM agent_usage WHERE bot=? AND owner=? AND day=?",
                (self.bot, self.owner, day),
            ).fetchone()[0]
            # A dry run is billed, but cannot enqueue QQ messages. The next
            # regular reservation still checks >=, with the same daily dedupe key.
            if n >= config.get("warn", 40) and not PREVIEW.get():
                self.db.enqueue(
                    f"agentquota:{self.key}:{day}",
                    "private",
                    self.owner,
                    f"今天后台已请求 GPT {n} 次。这是机器人自己的计数，账号剩余额度请以服务商为准。",
                    datetime.now(ZONE).replace(hour=23, minute=59, second=59).timestamp(),
                    c,
                )

    async def heartbeat(self):
        loop = asyncio.get_running_loop()
        previous = time.process_time()
        start = loop.time()
        while True:
            worst = 0.0
            for _ in range(60):
                now = loop.time()
                await asyncio.sleep(0.25)
                worst = max(worst, loop.time() - now - 0.25)
            # Retain one window peak per 15 seconds instead of 10M raw samples/month.
            with self.track("runtime"):
                measure("event_loop", worst * 1000)
            try:
                from pathlib import Path
                import os
                from packages.core.term_engine import engine

                cpu = time.process_time()
                rss = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
                stats = dict(
                    cpu=round(100 * (cpu - previous) / (loop.time() - start), 2),
                    rss=round(rss / 1048576, 1),
                    at=time.time(),
                    engine=engine(),
                )
                self.timings.write(
                    (
                        "INSERT INTO state VALUES('agent_performance',?,?) "
                        "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                        [(self.key, json.dumps(stats))],
                    ),
                    retry=False,
                )
                previous, start = cpu, loop.time()
            except (OSError, ValueError, IndexError):
                pass

    def summary(self, days=7):
        samples = {}
        source_counts = {}
        latest = (0, None)
        scope = (self.bot, self.owner, time.time() - days * 86400)

        def group(source, stage):
            key = (source, stage)
            if key not in samples:
                samples[key] = dict(source=source, stage=stage, count=0, failures=0, input=None, output=None)
                if stage in timings.STAGES:
                    samples[key]["slow"] = 0
            return samples[key]

        with closing(self.db.connect()) as c:
            # Keep a single WAL snapshot across both generations of timings.
            # The default connection uses MEMORY even for unbounded temp sorts.
            c.execute("PRAGMA temp_store=FILE")
            c.execute("BEGIN")
            ranks = timings.Percentiles(c)
            for source, stage, count, bins in timings.minutes(c, scope):
                if stage not in timings.STAGES:
                    continue
                if source not in _REPORT_SOURCES:
                    source = "legacy"
                group(source, stage)["count"] += count
                for tick, weight in bins.items():
                    ranks.add((source, stage), int(tick) / 10, weight)
            for source, stage, ms, first, inp, out, error, stamp in c.execute(
                "SELECT source,stage,ms,first_ms,input_tokens,output_tokens,outcome,at FROM agent_samples WHERE bot=? AND owner=? AND at>=?",
                scope,
            ):
                # Keep historical untagged samples while bounding group cardinality.
                if source not in _REPORT_SOURCES:
                    source = "legacy"
                if stage in ("gpt_call", "gpt_request") and error in gpt_recovery.KINDS and stamp > latest[0]:
                    latest = (stamp, error)
                if stage == "gpt_request":
                    stats = source_counts.setdefault(
                        source, dict(source=source, requests=0, successes=0, failures=0)
                    )
                    stats["requests"] += 1
                    stats["successes" if error == "ok" else "failures"] += 1
                    continue
                if stage not in STAGES:
                    continue
                row = group(source, stage)
                row["count"] += 1
                row["failures"] += error in {"failed", "error", "timeout"} or error in gpt_recovery.KINDS
                if stage in timings.STAGES and ms is not None and ms >= timings.SLOW_MS:
                    row["slow"] += 1
                if inp is not None:
                    row["input"] = (row["input"] or 0) + inp
                if out is not None:
                    row["output"] = (row["output"] or 0) + out
                ranks.add((source, stage), ms)
                if first is not None:
                    ranks.add((source, stage, "first"), first)
                    if stage == "gpt":
                        ranks.add("gpt_first", first)
            quantiles = ranks.resolve()
            usage = c.execute(
                "SELECT requests FROM agent_usage WHERE bot=? AND owner=? AND day=?",
                (self.bot, self.owner, today()),
            ).fetchone()
            turns, attempts = c.execute(
                "SELECT count(*),coalesce(sum(requests),0) FROM agent_foreground "
                "WHERE bot=? AND owner=? AND at>=?",
                scope,
            ).fetchone()
            recent = [
                dict(at=at, requests=count, steps=json.loads(steps))
                for at, count, steps in c.execute(
                    "SELECT at,requests,steps FROM agent_foreground WHERE bot=? AND owner=? AND at>=? "
                    "ORDER BY at DESC LIMIT 10",
                    scope,
                )
            ]
        empty = (None, None, None)
        for key, row in samples.items():
            row["p50"], row["p95"], row["p99"] = quantiles.get(key, empty)
            row["first"] = quantiles.get((*key, "first"), empty)[1]
        requests = sum(s["requests"] for s in source_counts.values())
        successes = sum(s["successes"] for s in source_counts.values())
        return dict(
            gpt_health=dict(
                requests=requests,
                successes=successes,
                failures=requests - successes,
                success_rate=round(100 * successes / requests, 1) if requests else None,
                connect_retries=sum(
                    v["count"] for (_, stage), v in samples.items() if stage == "connect_retry"
                ),
                first_ms_p95=quantiles.get("gpt_first", empty)[1],
                latest_error=latest[1],
                latest_error_at=latest[0] or None,
                by_source=list(source_counts.values()),
            ),
            foreground=dict(turns=turns, requests=attempts, recent=recent),
            samples=[samples[key] for key in sorted(samples)],
            requests=usage[0] if usage else 0,
            limits={"warn": 40, "limit": 0, **self.db.get_state("agent_limits", self.key, {})},
        )
